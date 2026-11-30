# 用铜几何相交关系建立连通图，并报告无法可靠建模的对象。
"""Read-only copper intersection graph. Unsupported geometry is never omitted silently."""
from collections import defaultdict,Counter
import math
from shapely.geometry import Point,LineString,Polygon,box
from shapely.ops import unary_union
from shapely import affinity,STRtree
from ..kicad.kicad_document import S,nodes,one,value
from ..conversion.repair.epro_fills import native_pieces,linear_contour
from ..conversion.repair.epro_outline import arc_geometry,at
from .epro_physical_audit import pad_details

# 从带有成对反向桥边的多边形中恢复轮廓环，并校验恢复前后的面积。
def unfracture(points):
    """Read exact opposite bridge edges like KiCad unfractureSingle (1665+).

    No buffer/repair/snap. Reject non-bridge intersections, branching loops,
    invalid reconstructed rings or a signed-area discrepancy.
    """
    points=list(map(tuple,points))
    if points[0]==points[-1]:points.pop()
    edges=Counter((a,b) for a,b in zip(points,points[1:]+points[:1]) if a!=b)
    removed=0
    for a,b in list(edges):
        n=min(edges[a,b],edges[b,a])
        if n:edges[a,b]-=n;edges[b,a]-=n;removed+=n
    if not removed:raise ValueError('invalid_polygon_without_exact_reverse_bridge')
    graph=defaultdict(list)
    for (a,b),n in edges.items():
        if n>1:raise ValueError('repeated_nonbridge_edge')
        if n:graph[a].append(b);graph[b].append(a)
    if any(len(v)!=2 for v in graph.values()):raise ValueError('unfractured_ring_branch')
    unseen=set(graph);rings=[]
    while unseen:
        start=min(unseen);prev=None;current=start;ring=[]
        while current not in ring:
            ring.append(current);unseen.discard(current)
            choices=[v for v in graph[current] if v!=prev];prev,current=current,sorted(choices)[0]
        if current!=start:raise ValueError('unfractured_loop_not_closed')
        g=Polygon(ring)
        if not g.is_valid or g.area==0:raise ValueError('unfractured_ring_invalid')
        rings.append(g)
    parents={i:min([j for j,p in enumerate(rings) if i!=j and p.covers(g)],key=lambda j:rings[j].area,default=None) for i,g in enumerate(rings)}
    def depth(i):return 0 if parents[i] is None else 1+depth(parents[i])
    result=unary_union([Polygon(g.exterior.coords,[rings[j].exterior.coords for j in parents if parents[j]==i]) for i,g in enumerate(rings) if depth(i)%2==0])
    signed=abs(sum(a[0]*b[1]-a[1]*b[0] for a,b in zip(points,points[1:]+points[:1]))/2)
    if not result.is_valid or abs(result.area-signed)>1e-6:raise ValueError('unfractured_signed_area_mismatch')
    return result

def polygon(node):
    pts=one(node,'pts')
    if not pts:raise ValueError('polygon_points_missing')
    if all(str(p[0])=='xy' for p in pts[1:]):xy=[p[1:3] for p in pts[1:]]
    else:
        sampled,_=linear_contour(native_pieces(pts));xy=[p[1:3] for p in sampled[1:]]
    g=Polygon(xy)
    if not g.is_valid:g=unfracture(xy)
    return g

def oval(w,h):
    if w<=0 or h<=0:raise ValueError('nonpositive_pad_size')
    if w==h:return Point(0,0).buffer(w/2,quad_segs=128)
    if w>h:return LineString([(-(w-h)/2,0),((w-h)/2,0)]).buffer(h/2,quad_segs=128)
    return LineString([(0,-(h-w)/2),(0,(h-w)/2)]).buffer(w/2,quad_segs=128)

# 在焊盘局部坐标系构造铜面，扣除钻孔后应用板上位置与方向。
def pad_shape(fp,pad):
    d=pad_details(fp,pad);w,h=d['size'];kind=str(pad[3])
    if kind=='rect':g=box(-w/2,-h/2,w/2,h/2)
    elif kind in ('circle','oval'):g=oval(w,h)
    elif kind=='roundrect':
        radius=min(w,h)*float(value(pad,'roundrect_rratio',0))
        if radius<0 or radius>min(w,h)/2:raise ValueError('invalid_roundrect_radius')
        g=box(-w/2+radius,-h/2+radius,w/2-radius,h/2-radius).buffer(radius,quad_segs=128) if radius else box(-w/2,-h/2,w/2,h/2)
    elif kind=='custom':g=unary_union([polygon(p) for p in one(pad,'primitives')[1:]])
    else:raise ValueError('unsupported_pad_shape:'+kind)
    if one(pad,'offset') or one(pad,'padstack'):raise ValueError('pad_offset_or_layer_stack_requires_explicit_geometry')
    if d['drill'][0]>0:
        # The aperture is in pad-local coordinates, including oval drills.
        g=g.difference(oval(*d['drill']))
    g=affinity.rotate(g,-d['angle'],origin=(0,0));return affinity.translate(g,*d['position'])

# 把可支持的焊盘、走线、过孔和铺铜展开为逐层几何，并收集无法处理的情况。
def copper_shapes(board):
    layers=[n[1] for n in one(board,'layers')[1:] if str(n[1]).endswith('.Cu')]
    shapes=[];diagnostics=[]
    def add(obj,layer,g,kind):
        if not g.is_valid:raise ValueError('invalid_target_geometry')
        shapes.append(dict(uuid=str(value(obj,'uuid')),net=str(value(obj,'net')),layer=layer,kind=kind,geometry=g))
    for fp in nodes(board,'footprint'):
        for pad in nodes(fp,'pad'):
            try:
                if str(pad[2])=='np_thru_hole':continue
                g=pad_shape(fp,pad);ls=one(pad,'layers')[1:]
                for layer in layers if '*.Cu' in ls else [l for l in ls if str(l).endswith('.Cu')]:add(pad,layer,g,'pad')
            except (ValueError,TypeError,IndexError) as exc:diagnostics.append(dict(uuid=str(value(pad,'uuid')),reason=str(exc)))
    for obj in board:
        if not isinstance(obj,list) or not obj:continue
        kind=str(obj[0])
        if kind not in ('segment','arc','via','zone','gr_poly','gr_line','gr_arc','gr_circle','gr_rect'):continue
        try:
            layer=value(obj,'layer')
            if kind=='zone':
                if one(obj,'keepout'):continue
                filled=nodes(obj,'filled_polygon')
                for p in filled:
                    lay=value(p,'layer',layer)
                    if str(lay).endswith('.Cu'):add(obj,lay,polygon(p),kind)
                continue
            if kind=='via':
                x,y=one(obj,'at')[1:3];g=Point(x,y).buffer(value(obj,'size')/2,quad_segs=128).difference(Point(x,y).buffer(value(obj,'drill')/2,quad_segs=128))
                endpoints=one(obj,'layers')[1:];lo,hi=sorted(layers.index(l) for l in endpoints)
                for lay in layers[lo:hi+1]:add(obj,lay,g,kind)
                continue
            if not str(layer).endswith('.Cu'):continue
            if kind in ('segment','gr_line'):g=LineString([one(obj,k)[1:3] for k in ('start','end')]).buffer(float(value(obj,'width',value(one(obj,'stroke') or [],'width',0)))/2,quad_segs=128)
            elif kind=='gr_poly':
                if str(value(obj,'fill'))!='yes':raise ValueError('unfilled_copper_polygon')
                g=polygon(obj)
            elif kind=='gr_rect':
                a,b=[one(obj,k)[1:3] for k in ('start','end')];g=box(min(a[0],b[0]),min(a[1],b[1]),max(a[0],b[0]),max(a[1],b[1]))
                if str(value(obj,'fill'))!='yes':raise ValueError('unfilled_copper_rectangle')
            elif kind=='gr_circle':
                a,b=[one(obj,k)[1:3] for k in ('center','end')]
                if str(value(obj,'fill'))!='yes':raise ValueError('unfilled_copper_circle')
                g=Point(a).buffer(math.dist(a,b),quad_segs=128)
            else:
                source=[S('arc'),*[one(obj,k) for k in ('start','mid','end')]]
                if any(x is None for x in source):raise ValueError('arc_missing_midpoint')
                curve=native_pieces([S('pts'),source])[0]
                _,r,_,sweep=arc_geometry(curve)
                n=max(2,math.ceil(abs(sweep)/(2*math.acos(max(-1,min(1,1-.00001/r))))))
                points=[at(curve,i/n) for i in range(n+1)]
                width=float(value(obj,'width',value(one(obj,'stroke') or [],'width',0)))
                g=LineString(points).buffer(width/2,quad_segs=128)
            add(obj,layer,g,kind)
        except (ValueError,TypeError,IndexError) as exc:diagnostics.append(dict(uuid=str(value(obj,'uuid')),kind=kind,reason=str(exc)))
    return shapes,diagnostics

# 用并查集合并同层相交的铜形，镀铜对象还可连接其跨层几何。
def connect_copper(shapes):
    parent=list(range(len(shapes)))
    def find(i):
        while parent[i]!=i:parent[i]=parent[parent[i]];i=parent[i]
        return i
    def union(a,b):
        a,b=find(a),find(b)
        if a!=b:parent[max(a,b)]=min(a,b)
    byid=defaultdict(list);bylayer=defaultdict(list)
    for i,s in enumerate(shapes):byid[s['uuid']].append(i);bylayer[s['layer']].append(i)
    # Separate islands of a zone share UUID but are NOT electrically joined.
    for indices in byid.values():
        if shapes[indices[0]].get('kind')=='zone':continue
        for i in indices[1:]:union(indices[0],i)
    for indices in bylayer.values():
        geos=[shapes[i]['geometry'] for i in indices];tree=STRtree(geos)
        for i,g in enumerate(geos):
            for j in tree.query(g,predicate='intersects'):
                if j>i:union(indices[i],indices[j])
    return {uid:find(indices[0]) for uid,indices in byid.items() if shapes[indices[0]].get('kind')!='zone'}

# 按飞针网络分组比较物理连通性，存在几何诊断时标记为部分测量。
def audit_connectivity(board,flying):
    from ..kicad.net_partitions import compare_net_partitions
    shapes,diagnostics=copper_shapes(board);groups=connect_copper(shapes)
    source=defaultdict(list);target=defaultdict(list)
    for e in flying['pins']:
        p=e['source'];pin=[p['PIN_NAME'],str(p['PIN_NO'])];source[p['NET_NAME']].append(pin)
        uid=e.get('target_uuid');target[groups.get(uid,('unrepresented',uid))].append(pin)
    differences=compare_net_partitions([{'pins':p} for p in source.values()],[{'pins':p} for p in target.values()])
    zero_area={s['uuid'] for s in shapes if s['kind']=='pad' and s['geometry'].is_empty}
    return dict(status='PARTIAL' if diagnostics else 'MEASURED',method='same-layer physical intersections; plated identities join layers; zone islands remain independent',
        approximation='round arcs sampled at 128 segments/quadrant; unsupported shapes reported',
        shape_count=len(shapes),diagnostics=diagnostics,differing_pin_count=len(differences),differences=differences,
        zero_area_pad_uuids=sorted(zero_area),zero_area_flying_rows=[e['source'] for e in flying['pins'] if e.get('target_uuid') in zero_area],
        caution='PARTIAL differences are candidates, not confirmed physical opens/shorts' if diagnostics else None)
