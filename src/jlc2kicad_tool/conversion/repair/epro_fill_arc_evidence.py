"""Verify V2 PCB FILL arc units independently against source Gerber commands."""
from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json
import math
from pathlib import Path
from shutil import copy2
from zipfile import BadZipFile, ZipFile

from gerbonara import GerberFile, MM
from gerbonara.graphic_objects import Region

from .epro_fills import arc_geometry, linear_contour, source_pieces, verify_fixed_graphics
from ...kicad.kicad_document import nodes, one, read, value, write


GERBER_LAYER = {'F.Cu': 'GTL', 'B.Cu': 'GBL', 'F.Mask': 'GTS', 'B.Mask': 'GBS'}
PLOT_COORDINATE_TOLERANCE_MM = .00003


def region_segments(region):
    convert = lambda point: tuple(region.unit.convert_to(MM, coordinate) for coordinate in point)
    return [(convert(a), convert(b), clockwise, convert(center) if clockwise is not None else None)
            for a,b,(clockwise,center) in region.iter_segments()]


def region_match(arcs, segments):
    """Require correspondence for every authored arc and one signed arc witness."""
    result = []
    for index, piece in arcs:
        a,b = [(x,-y) for x,y in (piece['start'],piece['end'])]
        raw_center,radius,_,sweep = arc_geometry(piece)
        center = (raw_center[0],-raw_center[1])
        choices = []
        tolerance = PLOT_COORDINATE_TOLERANCE_MM
        for j,(x,y,clockwise,c) in enumerate(segments):
            direct = max(math.dist(a,x),math.dist(b,y))
            reverse = max(math.dist(a,y),math.dist(b,x))
            if min(direct,reverse) > tolerance:
                continue
            if clockwise is not None and (clockwise != ((sweep>0) != (reverse<direct))
                                          or math.dist(center,c)>tolerance):
                continue
            choices.append({'source_piece_index':index,'plot_segment_index':j,'plot_start_mm':x,
                            'plot_end_mm':y,'plot_center_mm':c,'plot_clockwise':clockwise,
                            'source_center_mm':center,'source_radius_mm':radius,
                            'plot_command':'G01' if clockwise is None else ('G02' if clockwise else 'G03'),
                            'endpoint_delta_mm':min(direct,reverse)})
        if len(choices)!=1:
            return None
        result.append(choices[0])
    if any(r['plot_command']!='G01' for r in result) and len({r['plot_segment_index'] for r in result})==len(result):
        return result
    return None


def verified_regions(source, output, actions):
    """Unknown or ambiguous manufacturing data affects only its own FILL."""
    registry=source.parent/'制造文件对应.json'
    try:
        mapped=json.loads(registry.read_text(encoding='utf-8-sig'))[source.name]
        archive_path=(source.parent/mapped).resolve()
        with ZipFile(archive_path) as archive:
            layers={}
            audit=output/'fill-angle-source-Gerbers'
            audit.mkdir(exist_ok=True)
            for ext in sorted({GERBER_LAYER[a['layer']] for a in actions}):
                names=[n for n in archive.namelist() if Path(n).suffix.upper()=='.'+ext]
                if len(names)!=1:
                    continue
                data=archive.read(names[0])
                target=audit/('source.'+ext)
                target.write_bytes(data)
                gerber=GerberFile.open(target)
                regions=[(i,region_segments(obj)) for i,obj in enumerate(gerber.objects)
                         if isinstance(obj,Region) and obj.polarity_dark]
                layers[ext]=(regions,{'archive':str(archive_path),'member':names[0],
                                      'sha256':sha256(data).hexdigest()})
    except (OSError, KeyError, ValueError, TypeError, BadZipFile) as error:
        return {},[{'reason':'source_fill_arc_gerber_not_available','detail':str(error)}]

    found, skipped = {}, []
    for action in actions:
        path, = action['source_paths']
        pieces = source_pieces(path,(0,0),angle_divisor=1)
        arcs = [(i,p) for i,p in enumerate(pieces) if p['kind']=='arc']
        regions,metadata = layers.get(GERBER_LAYER[action['layer']],([],{}))
        matches = []
        for index, segments in regions:
            if len(segments) < len(arcs):
                continue
            correspondence = region_match(arcs,segments)
            if correspondence:
                matches.append({'gerber_region_object_index':index,'arc_segments':correspondence,**metadata})
        if len(matches)!=1:
            skipped.append({'source_id':action['source_id'],'reason':'signed_degree_arc_region_not_unique',
                            'matching_regions':len(matches)})
            continue
        found[action['graphic_uuid']]=matches[0]
    return found,skipped


def verify_sliver_source_feature(violation, actions, board_path, executable, policy):
    """Prove one warning from one arc by a whole-board and isolated substitution."""
    from ...native.backend import run_kicad
    from ...verify.epro_acceptance import policy_proof
    from .epro_repair import save

    if violation.get('type')!='copper_sliver' or violation.get('severity')!='warning' or violation.get('items'):
        return None
    board=read(board_path)
    output=board_path.parent/'fill-angle-feature-proof'
    output.mkdir(exist_ok=True)
    same_warning = lambda finding: finding==violation
    counts = []

    def trial(graphic, stem, *, isolated):
        work=output/stem
        work.mkdir(exist_ok=True)
        uid=value(graphic,'uuid')
        if isolated:
            # Header, settings and layer list, followed by the one copper feature.
            candidate=[item for item in board
                       if not isinstance(item,list) or str(item[0]) in ('version','generator','generator_version','general','paper','title_block','layers','setup')]
            candidate=[*candidate,graphic]
        else:
            candidate=[graphic if isinstance(item,list) and value(item,'uuid')==uid else item for item in board]
        path=work/'project.kicad_pcb'
        write(path,candidate)
        for suffix in ('.kicad_pro','.kicad_dru'):
            original=board_path.with_suffix(suffix)
            if original.is_file():
                copy2(original,path.with_suffix(suffix))
        report=work/'drc.json'
        command=run_kicad(executable,['pcb','drc','--all-track-errors','--severity-all','--format','json',
                                     '-o',str(report),str(path)],work,work/'runtime')
        if command.exit_code or not report.is_file():
            raise ValueError('isolated_copper_feature_drc_failed')
        findings=json.loads(report.read_text(encoding='utf-8-sig'))['violations']
        count=sum(same_warning(v) for v in findings)
        counts.append({'trial':stem,'matching_warning_count':count,'drc':str(report)})
        return count

    candidates=[]
    try:
        for i,action in enumerate(actions):
            if not action['layer'].endswith('.Cu') or not verify_fixed_graphics(board,[action]):
                continue
            # A G01 plot substitutes the endpoint chord for an authored arc.
            # Keep such source arcs and test them individually for causality.
            straight=[seg for seg in action['gerber_angle_evidence']['arc_segments'] if seg['plot_command']=='G01']
            if not straight:
                continue
            proposed=action['graphic']
            if trial(proposed,f'isolated-{i}',isolated=True)!=1:
                continue
            path, = action['source_paths']
            for j,segment in enumerate(straight):
                pieces=source_pieces(path,action['registration_mm'],angle_divisor=1)
                chord=pieces[segment['source_piece_index']]
                c,r,_,_=arc_geometry(chord)
                chord['kind']='line'
                replacement=deepcopy(proposed)
                replacement[replacement.index(one(replacement,'pts'))]=linear_contour(pieces)[0]
                if trial(replacement,f'isolated-{i}-chord-{j}',isolated=True)!=0:
                    continue
                if trial(replacement,f'whole-board-{i}-chord-{j}',isolated=False)!=0:
                    continue
                candidates.append({'source_record':action['source_record'],'graphic_uuid':action['graphic_uuid'],
                                   'source_arc_board_mm':{'start':chord['start'],'end':chord['end'],'center':c,'radius':r},
                                   'target_vertices_board_mm':[p[1:] for p in one(proposed,'pts')[1:]],
                                   'vertex_roundtrip_exact':True,'deviation':action['boundary_proof'],
                                   'gerber_expression':segment,'gerber_region':action['gerber_angle_evidence']})
    except (OSError, ValueError, KeyError, TypeError) as error:
        save(output/'evidence.json',{'status':'unverified','reason':str(error),'trials':counts})
        return None
    save(output/'evidence.json',{'status':'verified' if len(candidates)==1 else 'unverified',
                                 'candidates':candidates,'trials':counts})
    if len(candidates)==1:
        return policy_proof(policy,violation,'source_feature_and_vertex_roundtrip_verified',
                            {**candidates[0],'trials':counts})
    return None
