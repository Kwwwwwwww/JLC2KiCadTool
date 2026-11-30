# 将 Gerber 曝光图元按顺序合成为可用于制造对照的几何。
"""Composite Gerbonara primitives into Shapely geometry in file order.

The parser is Gerbonara; this adapter preserves dark/clear order, samples its
arcs, and uses geometric Boolean operations. It does not infer net membership.
"""
from pathlib import Path
from collections import Counter
import argparse, hashlib, json, math, sys, warnings

from gerbonara import GerberFile, MM, __version__ as gerbonara_version
from gerbonara import graphic_primitives as gp
from gerbonara.utils import approximate_arc
from shapely import affinity, __version__ as shapely_version
from shapely.geometry import Point, LineString, Polygon, GeometryCollection, box
from shapely.ops import polygonize_full, unary_union
from shapely.strtree import STRtree
from shapely.validation import explain_validity

VERIFIED_COMPOSITOR = 'object-local-aperture-winding-v3'

# 按圆的半径和允许误差确定圆弧采样密度。
def circle_quadrants(radius,error):
    if radius<=0:return 1
    angle=math.acos(max(-1,min(1,1-min(error,radius)/radius)))
    return max(16,min(1024,math.ceil(math.pi/(4*angle)))) if angle else 1024

# 将受支持的 Gerber 曝光图元转换为可执行布尔运算的几何。
def primitive_polygon(prim,error):
    if isinstance(prim,gp.Circle):
        if prim.r<=0:return GeometryCollection()
        return Point(prim.x,prim.y).buffer(prim.r,quad_segs=circle_quadrants(prim.r,error))
    if isinstance(prim,gp.Line):
        if prim.width<=0:return GeometryCollection()
        coords=[(prim.x1,prim.y1),(prim.x2,prim.y2)]
        line=Point(*coords[0]) if coords[0]==coords[1] else LineString(coords)
        return line.buffer(prim.width/2,quad_segs=circle_quadrants(prim.width/2,error),cap_style='round',join_style='round')
    if isinstance(prim,gp.Rectangle):
        rect=box(prim.x-prim.w/2,prim.y-prim.h/2,prim.x+prim.w/2,prim.y+prim.h/2)
        return affinity.rotate(rect,prim.rotation,origin=(prim.x,prim.y),use_radians=True) if prim.rotation else rect
    if isinstance(prim,gp.Arc) and prim.is_circle:
        radius=math.hypot(prim.x1-prim.cx,prim.y1-prim.cy)
        q=circle_quadrants(radius+prim.width/2,error)
        outer=Point(prim.cx,prim.cy).buffer(radius+prim.width/2,quad_segs=q)
        inner=Point(prim.cx,prim.cy).buffer(max(0,radius-prim.width/2),quad_segs=q)
        return outer.difference(inner)
    if isinstance(prim,gp.Arc):
        prim=prim.to_arc_poly()
    if isinstance(prim,gp.ArcPoly):
        if len(prim.outline)<3:return GeometryCollection()
        pts=[]
        for p, q, (clockwise, center) in prim.segments:
            if clockwise is None:
                pts.append(p)
            elif p == center and math.dist(q,center)<=8*max(math.ulp(v) for v in (*p,*q,*center)):
                # A zero-radius, zero-length arc is exactly a point.
                # Rotation of degenerate aperture geometry can leave a few
                # IEEE-754 ulps at the endpoint (not a dimensional tolerance).
                if q != center:
                    warnings.warn(f'Zero-radius arc endpoint normalized within 8 ULP: {p}, {q}',RuntimeWarning)
                pts.append(p)
            elif p == center:
                raise ValueError('zero-radius arc with different end point')
            else:
                pts.extend(list(approximate_arc(*center, *p, *q, clockwise, max_error=error))[:-1])
        if len(pts)<3:return GeometryCollection()
        return Polygon(pts)
    raise NotImplementedError(f'Unsupported Gerbonara primitive: {type(prim).__name__}')

# 在固定步距的栅格上独立核对候选轮廓覆盖范围。
def validate_contour_raster(points, geometry, pitch=.02):
    """Scan-convert the original directed walk independently from polygonization."""
    import numpy as np
    from shapely import contains_xy, prepare

    edges = np.asarray(points, dtype=float)
    start, end = edges[:-1], edges[1:]
    min_x, min_y, max_x, max_y = geometry.bounds
    pitch = min(pitch, min(max_x-min_x, max_y-min_y)/32)
    xs = np.arange(min_x + (math.sqrt(5)-2)*pitch, max_x, pitch)
    ys = np.arange(min_y + (math.sqrt(2)-1)*pitch, max_y, pitch)
    prepare(geometry)
    raw_count = reconstructed_count = mismatch = winding_parity_mismatch = 0
    for y in ys:
        up = (start[:, 1] <= y) & (end[:, 1] > y)
        down = (end[:, 1] <= y) & (start[:, 1] > y)
        active = up | down
        a, b = start[active], end[active]
        crossings = a[:, 0] + (y-a[:, 1])*(b[:, 0]-a[:, 0])/(b[:, 1]-a[:, 1])
        indices = np.searchsorted(xs, crossings, side='right')
        increments = np.bincount(indices, weights=np.where(up[active], 1, -1),
                                 minlength=xs.size+1).astype(np.int64)
        winding = np.cumsum(increments)[:-1]
        parity = (winding & 1) != 0
        filled = winding != 0
        predicted = contains_xy(geometry, xs, y)
        raw_count += int(np.count_nonzero(filled))
        reconstructed_count += int(np.count_nonzero(predicted))
        mismatch += int(np.count_nonzero(filled != predicted))
        winding_parity_mismatch += int(np.count_nonzero(filled != parity))
    return {'pitch_mm': pitch, 'samples': int(xs.size*ys.size),
            'raw_area_mm2': raw_count*pitch**2,
            'reconstructed_area_mm2': reconstructed_count*pitch**2,
            'interior_mismatch_pixels': mismatch,
            'winding_vs_even_odd_mismatch_pixels': winding_parity_mismatch}


# 尝试恢复无效轮廓，并收集可用于制造对照的重建证据。
def reconstruct_contour(shape, primitive=None):
    """Resolve zero-width retraces and touching loops using their directed edges.

    Ucamco Gerber 2026.05 §§4.10.1 and 4.10.3 fill each contour separately.
    Coincident reverse cut-ins cancel. Some writers emit a partially retraced
    edge or shared vertex. Accept those only when every unused edge cancels,
    all faces agree under winding and even/odd, and area and raster agree.
    An ambiguous true crossing is an error, not a generic polygon repair.
    """
    import numpy as np

    raw_points = list(shape.exterior.coords)
    points = raw_points
    collapsed_vertices = 0
    if isinstance(primitive, gp.Arc) and not primitive.is_circle:
        center = (primitive.cx, primitive.cy)
        radius = math.dist((primitive.x1, primitive.y1), center)
        ulps = 8*max(math.ulp(v) for v in (*center, primitive.x1, primitive.y1, radius, primitive.width))
        if abs(radius-primitive.width/2) <= ulps:
            points = []
            for vertex in raw_points:
                vertex = center if math.dist(vertex, center) <= ulps else vertex
                if points and vertex == center and points[-1] == center:
                    collapsed_vertices += 1
                    continue
                points.append(vertex)
            if points[-1] != points[0]:
                points.append(points[0])
    edges = [(a, b) for a, b in zip(points, points[1:]) if a != b]
    directed = Counter(edges)
    exact_reverse = sum(min(count, directed[b, a])
                        for (a, b), count in directed.items() if a < b)
    decomposed = unary_union(LineString(points))
    faces, cuts, dangles, invalid = polygonize_full(decomposed)
    if not invalid.is_empty or not faces.geoms:
        raise ValueError('contour has no unambiguous bounded faces')
    unused = [*cuts.geoms, *dangles.geoms]
    if unused:
        segments = [LineString((a, b)) for a, b in edges]
        index = STRtree(segments)
        for path in unused:
            coords = list(path.coords)
            for p, q in zip(coords, coords[1:]):
                interval = LineString((p, q))
                signs = []
                for hit in index.query(interval):
                    if not segments[hit].covers(interval):
                        continue
                    a, b = edges[hit]
                    alignment = (b[0]-a[0])*(q[0]-p[0]) + (b[1]-a[1])*(q[1]-p[1])
                    signs.append(1 if alignment > 0 else -1)
                if not signs or sum(signs):
                    raise ValueError('contour contains an unmatched retrace segment')

    start, end = np.asarray(edges, dtype=float).transpose(1, 0, 2)
    dx, dy = (end-start).T
    origin = points[0]
    signed_area = .5*math.fsum(
        (a[0]-origin[0])*(b[1]-origin[1])-(b[0]-origin[0])*(a[1]-origin[1])
        for a,b in edges)
    counts = Counter()
    filled = []
    for face in faces.geoms:
        x, y = face.representative_point().coords[0]
        cross = dx*(y-start[:,1])-dy*(x-start[:,0])
        up = (start[:,1] <= y) & (end[:,1] > y) & (cross > 0)
        down = (end[:,1] <= y) & (start[:,1] > y) & (cross < 0)
        winding = int(np.count_nonzero(up)-np.count_nonzero(down))
        counts[winding] += 1
        if not winding:
            continue
        if winding not in (-1, 1) or winding*signed_area <= 0:
            raise ValueError('contour has conflicting face winding')
        filled.append(face)

    geometry = unary_union(filled)
    area_error = abs(geometry.area-abs(signed_area))
    if geometry.is_empty or not geometry.is_valid or area_error > max(1e-9, 1e-10*abs(signed_area)):
        raise ValueError('contour does not conserve signed area')
    raster = validate_contour_raster(raw_points, geometry)
    if raster['interior_mismatch_pixels'] or raster['winding_vs_even_odd_mismatch_pixels']:
        raise ValueError('contour raster validation disagrees with reconstructed faces')
    return geometry, {'signed_area_mm2': signed_area, 'area_conservation_error_mm2': area_error,
                      'exact_reverse_edges': exact_reverse, 'face_winding_counts': dict(counts),
                      'zero_net_retrace_segments': sum(len(p.coords)-1 for p in unused),
                      'collapsed_arc_ulp_vertices': collapsed_vertices,
                      'raster': raster}


# 为制造对照启用严格的轮廓重建验证。
def build_verified_geometry(path, error=.0005, dx=0, dy=0):
    """Use proved contour reconstruction for manufacturing comparison only."""
    return build_geometry(path, error, dx, dy, verify_contours=True)

build_verified_geometry.compositor_version = VERIFIED_COMPOSITOR


# 先在单个曝光对象内处理透明孔，再按文件的暗色和清除顺序合成整层。
def build_geometry(path,error=.0005,dx=0,dy=0,*,verify_contours=False):
    notes=[];repairs=[];verified=[];counts=Counter();polarity=Counter()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        source=GerberFile.open(path)
        image=GeometryCollection();batch=[];batch_polarity=None
        def apply_batch(current, items, is_dark):
            if not items:return current
            block=unary_union(items)
            return current.union(block) if is_dark else current.difference(block)
        for index,obj in enumerate(source.objects):
            object_shape=GeometryCollection()
            current=bool(obj.polarity_dark)
            for pindex,prim in enumerate(obj.to_primitives(unit=MM)):
                counts[type(prim).__name__]+=1
                polarity['dark' if prim.polarity_dark else 'clear']+=1
                shape=primitive_polygon(prim,error)
                if shape.is_empty:continue
                if not shape.is_valid:
                    before=shape.area;reason=explain_validity(shape)
                    proof = {}
                    if verify_contours:
                        try:
                            shape, proof = reconstruct_contour(shape, prim)
                        except ValueError as exc:
                            raise ValueError(f'Gerber contour at {index}/{pindex}: {reason}: {exc}') from exc
                    else:
                        shape=shape.buffer(0)
                        if not shape.is_valid:raise RuntimeError(f'Cannot repair invalid primitive at {index}/{pindex}')
                    record = {'object_index':index,'primitive_index':pindex,'reason':reason,
                              'area_before_mm2':before,'area_after_mm2':shape.area,**proof}
                    (verified if verify_contours else repairs).append(record)
                # Ucamco §4.4.6 / §4.5.2: aperture holes are transparent,
                # not global erasures. Gerbonara inverts primitive polarity
                # on negative objects; normalize it within each object first.
                exposure_on=bool(prim.polarity_dark)==current
                object_shape=(object_shape.union(shape) if exposure_on else object_shape.difference(shape))
            if object_shape.is_empty:continue
            if batch_polarity is not None and batch_polarity!=current:
                image=apply_batch(image,batch,batch_polarity);batch=[]
            batch_polarity=current;batch.append(object_shape)
        image=apply_batch(image,batch,batch_polarity)
        notes=[{'category':w.category.__name__,'message':str(w.message)} for w in caught]
    if dx or dy:image=affinity.translate(image,xoff=dx,yoff=dy)
    polys=list(image.geoms) if image.geom_type=='MultiPolygon' else ([image] if image.geom_type=='Polygon' else [])
    return image,{'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
                 'compositor':VERIFIED_COMPOSITOR if verify_contours else 'object-local-aperture-v2',
                 'object_count':len(source.objects),'primitive_types':dict(counts),'primitive_polarity':dict(polarity),
                 'arc_sagitta_tolerance_mm':error,'translation_mm':[dx,dy],
                 'area_mm2':image.area,'bounds_mm':list(image.bounds),'is_valid':image.is_valid,
                 'islands':len(polys),'holes':sum(len(p.interiors) for p in polys),
                 'repairs':repairs,'verified_contours':verified,'warnings':notes}
