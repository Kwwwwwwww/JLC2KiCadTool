"""Conservative matching and lossless KiCad model insertion. No converter mutations."""
from __future__ import annotations
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import math
import statistics


class Unsupported(ValueError):
    pass


@dataclass
class Component:
    ref: str
    x: float
    y: float
    angle: float
    side: str
    footprint: str = ''
    raw: dict | None = None
    uid: str = ''

    @property
    def key(self):
        return self.uid or self.ref


def finite(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise Unsupported('missing or non-finite coordinate')
    return float(value)


def unique_map(items):
    refs=Counter(c.key for c in items)
    bad=sorted(k for k,v in refs.items() if not k or v != 1)
    if bad:
        raise Unsupported(f'empty or duplicate references: {bad}')
    return {c.key:c for c in items}


def angular_error(a,b):
    return abs((a-b+180)%360-180)


def verify_board_alignment(source, target, tolerance=0.002):
    """Require a single translation and Y inversion; never fit a scale/rotation."""
    unique_map(source);unique_map(target)
    sc=Counter(c.ref for c in source);tc=Counter(c.ref for c in target)
    src={c.ref:c for c in source if sc[c.ref]==1};dst={c.ref:c for c in target if tc[c.ref]==1}
    common=sorted(set(src)&set(dst))
    if len(common)<3:
        raise Unsupported('at least three source/target anchors required')
    xs=[dst[r].x-src[r].x for r in common]
    ys=[dst[r].y+src[r].y for r in common]
    offset=(statistics.median(xs),statistics.median(ys))
    if max(math.dist((src[a].x,src[a].y),(src[b].x,src[b].y)) for a in common for b in common)<1:
        raise Unsupported('insufficient spatial separation of anchors')
    errors={};pairs={};used=set();distances=[]
    for s in source:
        candidates=[t for t in target if s.ref==t.ref and s.side==t.side and angular_error(s.angle,t.angle)<=.001
                    and math.dist((t.x,t.y),(s.x+offset[0],-s.y+offset[1]))<=tolerance]
        if len(candidates)!=1 or candidates[0].key in used:
            errors[s.key]={'candidate_count':len(candidates),'source':s.__dict__}
        else:
            t=candidates[0];pairs[s.key]=t.key;used.add(t.key)
            distances.append(math.dist((t.x,t.y),(s.x+offset[0],-s.y+offset[1])))
    if errors:
        raise Unsupported('source/target placement conflict: '+json.dumps(errors,ensure_ascii=False))
    return {'offset_mm':offset,'anchors':len(common),'max_error_mm':max(distances),'pairs':pairs,
            'target_without_source':sorted(set(c.key for c in target)-used)}


def verify_planar_matrix(matrix):
    if len(matrix)!=3 or any(len(r)!=4 for r in matrix):
        raise Unsupported('expected a 3x4 rigid transform')
    m=[[finite(x) for x in row] for row in matrix]
    if any(abs(m[i][j]-v)>1e-7 for i,j,v in [(0,2,0),(1,2,0),(2,0,0),(2,1,0),(2,2,1)]):
        raise Unsupported('tilted, mirrored or bottom-side assembly placement unsupported')
    a,b=m[0][0],m[1][0]
    if abs(a*a+b*b-1)>1e-7 or abs(m[0][1]+b)>1e-7 or abs(m[1][1]-a)>1e-7:
        raise Unsupported('scaled, sheared or reflected assembly placement unsupported')
    return math.degrees(math.atan2(b,a))


def model_transform(component, matrix, board_top, tolerance=0.01):
    """STEP world placement -> front footprint-local model placement, in mm."""
    if component.side!='F.Cu':
        raise Unsupported('bottom-side source semantics not verified')
    angle=verify_planar_matrix(matrix)
    dx=finite(matrix[0][3])-component.x;dy=finite(matrix[1][3])-component.y
    if tolerance is not None and math.hypot(dx,dy)>tolerance:
        raise Unsupported(f'STEP/source coordinate conflict: {math.hypot(dx,dy):.6f} mm')
    theta=math.radians(component.angle);c=math.cos(theta);s=math.sin(theta)
    return {'offset':[c*dx+s*dy,-s*dx+c*dy,finite(matrix[2][3])-finite(board_top)],
            'rotate':[0.,0.,-((angle-component.angle+180)%360-180)],'scale':[1.,1.,1.],
            'position_error_mm':math.hypot(dx,dy)}


def match_component(label_ref, position, source, used, tolerance=0.01):
    """Explicit reference takes precedence; spatial fallback must be unique."""
    unique_map(source)
    named=[c for c in source if c.ref==label_ref]
    if named:
        candidates=[c for c in named if math.dist(position,(c.x,c.y))<=tolerance]
        if len(candidates)!=1:
            raise Unsupported('explicit reference has conflicting or ambiguous source coordinates')
        item=candidates[0]
        method='reference_and_coordinates'
    else:
        candidates=[c for c in source if c.side=='F.Cu' and math.dist(position,(c.x,c.y))<=tolerance]
        if len(candidates)!=1:
            raise Unsupported(f'coordinate match is not unique: {len(candidates)} candidates')
        item=candidates[0];method='unique_coordinates'
    if item.key in used:
        raise Unsupported('multiple STEP instances target one footprint')
    return item,method


def match_assembly_item(item, source, used, bbox):
    """Named offset models require exact metadata and a geometric cross-check.

    STEP is authoritative for already-assembled shape transforms. Source 3D
    transform offsets only check association; they are not applied a second time.
    """
    ref=item['instance_name'];product=item['product_name'];m=item['matrix']
    named=[c for c in source if c.ref==ref]
    if not named:
        c,method=match_component(ref,(m[0][3],m[1][3]),source,used)
        attrs=(c.raw or {}).get('attributes',{})
        title=attrs.get('3D Model Title')
        parts=product.split('~')
        if not attrs.get('3D Model') or not title or len(parts)!=4 or parts[1:3]!=[c.footprint,title]:
            raise Unsupported('coordinate candidate lacks corroborating model/footprint metadata')
        # Verify metadata and geometry using the resolved reference without
        # changing the raw evidence retained in the report.
        resolved={**item,'instance_name':c.ref,'product_name':c.ref+'~'+'~'.join(parts[1:])}
        c,_=match_assembly_item(resolved,[c],used,bbox)
        return c,'unique_coordinates_and_model_metadata'
    angle=verify_planar_matrix(m);candidates=[]
    for c in named:
        attrs=(c.raw or {}).get('attributes',{})
        title=attrs.get('3D Model Title')
        if not attrs.get('3D Model') or not title or not product.startswith(f'{c.ref}~{c.footprint}~{title}~'):
            continue
        raw=attrs.get('3D Model Transform')
        if not isinstance(raw,str):continue
        try:values=[finite(float(x)) for x in raw.split(',')]
        except (ValueError,Unsupported):continue
        if len(values)!=9 or min(values[:2])<=0 or values[2]<0 or any(abs(x)>1e-8 for x in values[4:6]):continue
        if c.side!='F.Cu' or angular_error(angle,c.angle+values[3])>0.001:continue
        r=math.radians(c.angle);x,y=values[6]*.0254,values[7]*.0254
        expected=(c.x+math.cos(r)*x-math.sin(r)*y,c.y+math.sin(r)*x+math.cos(r)*y)
        if bbox is None or not (bbox[0]-.01<=expected[0]<=bbox[3]+.01 and bbox[1]-.01<=expected[1]<=bbox[4]+.01):continue
        candidates.append(c)
    if len(candidates)!=1:
        raise Unsupported(f'metadata/rotation/geometry association is not unique: {len(candidates)} candidates')
    c=candidates[0]
    if c.key in used:raise Unsupported('multiple STEP instances target one footprint')
    return c,'reference_footprint_model_rotation_and_geometry'


def child_spans(text):
    """Locate direct child expressions, respecting escaped strings/comments."""
    depth=0;start=None;quoted=False;escaped=False;comment=False
    for i,ch in enumerate(text):
        if comment:
            if ch=='\n':comment=False
            continue
        if quoted:
            if escaped:escaped=False
            elif ch=='\\':escaped=True
            elif ch=='"':quoted=False
            continue
        if ch=='"':quoted=True
        elif ch==';':comment=True
        elif ch=='(':
            depth+=1
            if depth==2:start=i
        elif ch==')':
            if depth==2:yield start,i+1
            depth-=1
            if depth<0:raise Unsupported('unbalanced KiCad expression')
    if depth or quoted:raise Unsupported('incomplete KiCad expression')


def insert_models(text, bindings):
    """Insert only model child text. Everything else stays byte-identical."""
    import sexpdata
    edits=[];seen=set()
    for start,end in child_spans(text):
        block=text[start:end]
        if not block.startswith('(footprint'):
            continue
        fp=sexpdata.loads(block)
        refs=[n[2] for n in fp if isinstance(n,list) and len(n)>2 and str(n[0])=='property' and n[1]=='Reference']
        if len(refs)!=1:raise Unsupported('footprint requires one Reference')
        ref=refs[0]
        uuids=[str(n[1]) for n in fp if isinstance(n,list) and len(n)==2 and str(n[0])=='uuid']
        if len(uuids)>1:raise Unsupported('duplicate footprint UUID field')
        key=uuids[0] if uuids else ref
        if key not in bindings:continue
        if key in seen:raise Unsupported('duplicate target footprint identity')
        seen.add(key)
        if any(isinstance(n,list) and n and str(n[0])=='model' for n in fp):
            raise Unsupported(f'{ref}: existing model conflict')
        b=bindings[key]
        def xyz(key):return ' '.join(f'{v:.9f}' for v in b[key])
        model='\n\t\t(model '+json.dumps(b['path'])+'\n'+''.join(
            f'\t\t\t({k} (xyz {xyz(k)}))\n' for k in ['offset','scale','rotate'])+'\t\t)\n\t'
        edits.append((end-1,model))
    if seen!=set(bindings):raise Unsupported('binding refers to missing target footprint')
    for offset,value in reversed(edits):text=text[:offset]+value+text[offset:]
    return text


def without_models_ast(text):
    import sexpdata
    root=sexpdata.loads(text)
    for node in root:
        if isinstance(node,list) and node and str(node[0])=='footprint':
            node[:]=[n for n in node if not (isinstance(n,list) and n and str(n[0])=='model')]
    return root


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()
