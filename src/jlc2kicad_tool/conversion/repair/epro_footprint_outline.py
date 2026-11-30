"""Remove source-proven duplicate footprint strokes from a closed board outline."""
from collections import defaultdict
import json
import math
from zipfile import ZipFile

from shapely.geometry import LineString, Point

from ...kicad.kicad_document import nodes, one, prop, read, value
from .epro_outline import parse_outline, validate
from .epro_outline_evidence import reference_primitives
from .epro_regions import registration


def redundant_stroke(stroke, width, edge, edge_width):
    # Equal/shorter collinear centerline, and no fatter than the retained pen.
    return 0 < width <= edge_width and all(edge.distance(Point(p)) <= 1e-9 for p in stroke.coords)


def line(node):
    return LineString([one(node,k)[1:3] for k in ('start','end')])


def width(node):
    return float(value(one(node,'stroke') or [],'width',0))


def plan_footprint_outline(source, rows, board, output):
    from ...source.epro_preprocess import discover_outline_reference
    from ...verify.epro_source_parity import strict_rows

    edges=[n for n in board if isinstance(n,list) and str(n[0]).startswith('gr_') and value(n,'layer')=='Edge.Cuts']
    if len(edges)<3 or any(str(n[0])!='gr_line' for n in edges):
        return [],[],{'reason':'requires_closed_straight_board_outline'}
    pieces=[dict(kind='line',start=tuple(line(n).coords[0]),end=tuple(line(n).coords[-1]),
                 width=width(n),angle=None,source_id=str(value(n,'uuid')),index=0) for n in edges]
    closed,crossings=validate(pieces)
    if not closed or crossings:
        return [],[],{'reason':'board_only_outline_not_confirmed_closed'}
    refs=defaultdict(list)
    fields=defaultdict(dict)
    for r in rows:
        if r[0]=='ATTR' and len(r)>8:
            fields[r[3]][r[7]]=r[8]
    for component,attrs in fields.items():
        if attrs.get('Designator') and attrs.get('Footprint'):
            refs[attrs['Designator']].append((component,attrs['Footprint']))
    footprints=nodes(board,'footprint')
    candidates=[(f,n) for f in footprints if value(f,'layer')=='F.Cu'
                for n in nodes(f,'fp_line') if value(n,'layer')=='Edge.Cuts']
    if not candidates:
        return [],[],{'reason':'no_footprint_edge_lines'}
    path,gerber=discover_outline_reference(source,output/'footprint-outline-source.epro')
    if path is None:
        return [],[],{'reason':'no_verified_source_GKO'}
    plot=[(p,LineString([tuple(float(v)*.0254 for v in p[k]) for k in ('start','end')]))
          for p in reference_primitives(path) if p['kind']=='line']
    shift_x,shift_y=registration(rows,board)
    actions=[]
    changes={}
    def signature(n):
        return [one(n,k) for k in ('start','end','layer','stroke')]
    def plot_matches(geometry, stroke_width):
        return [p['source_id'] for p,q in plot
                if abs(float(p['width'])*.0254-stroke_width)<=.000001
                and geometry.hausdorff_distance(q)<=.001]
    with ZipFile(source) as archive:
        for footprint,shape in candidates:
            ref=prop(footprint,'Reference')
            binding=refs[ref]
            if len(binding)!=1 or sum(f[1]==footprint[1] for f in footprints)!=1:
                continue
            cid,fid=binding[0]
            member=f'FOOTPRINT/{fid}.efoo'
            records=strict_rows(archive,member)
            canvases=[r for r in records if r[0]=='CANVAS']
            if len(canvases)!=1:
                continue
            cx,cy=canvases[0][1:3]
            local=line(shape)
            def corresponds(row):
                if len(row)!=8 or row[0]!='POLY' or row[4]!=11 or row[3] or len(row[6])!=5 or row[6][2]!='L':
                    return False
                a,b,_,d,e=row[6]
                authored=LineString([((x-cx)*.0254,-(y-cy)*.0254) for x,y in ((a,b),(d,e))])
                return authored.hausdorff_distance(local)<=.000355 and abs(float(row[5])*.0254-width(shape))<=.000251
            matches=[r for r in records if corresponds(r)]
            if len(matches)!=1:
                continue
            x,y,*angle=one(footprint,'at')[1:]
            rad=math.radians(angle[0] if angle else 0)
            world=LineString([(x+math.cos(rad)*a+math.sin(rad)*b,y-math.sin(rad)*a+math.cos(rad)*b)
                              for a,b in local.coords])
            contains=[edge for edge in edges if redundant_stroke(world,width(shape),line(edge),width(edge))]
            if len(contains)!=1:
                continue
            owner,=contains
            map_to_gerber=lambda geo:LineString([(a-shift_x,shift_y-b) for a,b in geo.coords])
            plot_owner=plot_matches(map_to_gerber(line(owner)),width(owner))
            plot_shape=plot_matches(map_to_gerber(world),width(shape))
            if len(plot_owner)!=1 or len(plot_shape)!=1 or plot_owner==plot_shape:
                continue
            lib,item=str(footprint[1]).split(':',1)
            mod=(output/(lib+'.pretty')/(item+'.kicad_mod')).resolve()
            if not mod.is_relative_to(output.resolve()) or not mod.is_file():
                continue
            change=changes.get(mod,{'path':mod,'before':mod.read_bytes(),'after':read(mod)})
            imported=change['after']
            originals=[n for n in nodes(imported,'fp_line') if signature(n)==signature(shape)]
            if len(originals)!=1:
                continue
            imported.remove(originals[0])
            changes[mod]=change
            actions.append({'footprint_uuid':str(value(footprint,'uuid')),'shape_uuid':str(value(shape,'uuid')),
                            'retained_edge_uuid':str(value(owner,'uuid')),'reference':ref,
                            'source_component_id':cid,'source_footprint_member':member,'source_record':matches[0],
                            'gko_owner':plot_owner[0],'gko_duplicate':plot_shape[0],
                            'target_stroke_mm':list(world.coords),'basis':'complete collinear stroke containment on an independently closed outline'})
    return actions,list(changes.values()),gerber


def repair_redundant_footprint_outline(source,pcb_id,output,executable):
    from ...native.check_determinism import canonical, drc_multiset, key
    from ...source.epro_net_audit import source_records
    from .epro_repair import run_drc, save, transactional_stage
    from .pcb_mask_clearance import drc_regression

    stem='redundant-footprint-outline'
    board_path=output/'project.kicad_pcb'
    try:
        actions,library_changes,evidence=plan_footprint_outline(source,source_records(source,pcb_id),read(board_path),output)
    except (OSError,ValueError,KeyError,TypeError,IndexError) as exc:
        actions,library_changes,evidence=[],[],{'reason':str(exc)}
    path=output/(stem+'-proof.json')
    save(path,{'actions':actions,'evidence':evidence})
    def apply(board,planned):
        by_parent={str(value(f,'uuid')):f for f in nodes(board,'footprint')}
        for action in planned:
            footprint=by_parent[action['footprint_uuid']]
            shape,=[x for x in nodes(footprint,'fp_line') if value(x,'uuid')==action['shape_uuid']]
            footprint.remove(shape)
    copper={}
    def drc(label):
        result=run_drc(executable,output,label)
        copper[label]=sorted((value(z,'uuid'),key(canonical(p))) for z in nodes(read(board_path),'zone')
                             for p in nodes(z,'filled_polygon') if str(value(p,'layer')).endswith('.Cu'))
        return result
    def regression(before,after):
        result=drc_regression(before,after,set())
        same_copper=copper[stem+'-before']==copper[stem+'-after']
        same_connectivity=drc_multiset({**before,'violations':[]})==drc_multiset({**after,'violations':[]})
        result.update(copper_fill_unchanged=same_copper,connectivity_and_parity_unchanged=same_connectivity)
        if not (same_copper and same_connectivity):
            result['status']='error'
        return result
    result=transactional_stage(output,stem,actions,apply,drc,removed_graphics={a['shape_uuid'] for a in actions},
                               file_changes=library_changes,regression=regression)
    return {'status':result['status'],'report':stem+'-report.json','proof':path.name}
