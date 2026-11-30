from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID
import json,os,unittest
from sexpdata import loads
from jlc2kicad_tool.kicad.kicad_document import nodes,value,write
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules,_matrix
from jlc2kicad_tool.conversion.rules.epro2_region_scope import ARC_SCOPE,apply_hole_regions
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.source.epro2 import Record
from jlc2kicad_tool.source.epro2_design import uid
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from test_epro2_linear_fill_regions import filled_fixture


def fixture():
    board,doc,areas,model=filled_fixture()
    board[:]=[n for n in board if not isinstance(n,list) or str(n[0]) not in ('gr_poly','via','group')]
    for i,(x,y) in enumerate(((14,12),(24,12),(20,15),(14,17))):
        key=uid(doc.uuid,'ARC',str(i))
        if i!=3:doc.records.append(Record('ARC',str(i),100+i,100+i,{'arcType':'DOT'}))
        board.append(loads(f'(arc (start {x-1} {y}) (mid {x} {y+1}) (end {x+1} {y})'
                           f' (width 0.1) (layer "F.Cu") (net "A") (uuid "{key}"))'))
        board.append(loads(f'(via (at {x} {y+1.3}) (size 0.4) (drill 0.2) (layers "F.Cu" "B.Cu")'
                           f' (net "B") (uuid "{UUID(int=i+1)}"))'))
    plan=PlannedRules()
    _matrix(plan,model.rules[0],model.rules[0].context.safeSpacing[0],None,relation='objects',pours=(),all_pours=())
    for rule in plan.rules:
        rule['condition']+=' && '+' && '.join(f"!{side}.intersectsArea('{a['name']}')" for a in areas for side in ('A','B'))
    return board,doc,areas,model,plan


class ArcRegionTest(unittest.TestCase):
    def test_source_arc_group_keeps_geometry_and_boundary_guard(self):
        board,doc,areas,model,plan=fixture();before=deepcopy(board)
        result=apply_hole_regions(plan,doc,model,board,areas,[],lambda *a,**kw:None)
        self.assertEqual(result['arc_track_count'],3)
        self.assertEqual([n for n in board if not isinstance(n,list) or str(n[0])!='group'],before)
        self.assertTrue(any(ARC_SCOPE in r['condition'] and 'enclosedByArea' in r['condition'] and 'intersectsArea' in r['condition'] for r in plan.rules))

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_inside_outside_crossing_unknown_and_value_edit(self):
        board,doc,areas,model,plan=fixture()
        apply_hole_regions(plan,doc,model,board,areas,[],lambda *a,**kw:None)
        with TemporaryDirectory() as temp:
            root=Path(temp);folder=root/'project';folder.mkdir()
            write(folder/'project.kicad_pcb',board);(folder/'project.kicad_pro').write_text('{}',encoding='utf8')
            runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/'work')
            for mode,expected in (('original',{2,3,4}),('edited',{1,2,3,4})):
                if mode=='edited':
                    for r in plan.rules:
                        if r.get('source_region_membership') and r.get('cell')==[12,0] and r['source_rule']=='First':
                            r['bounds']['min']='0.3'
                (folder/'project.kicad_dru').write_text(render_rules(plan),encoding='utf8')
                runner.analyse_saved(folder,mode,parity=False,rpt=False)
                for stage in ('refill-save','reopened'):
                    report=json.loads((runner.reports/f'{mode}-{stage}.json').read_bytes())
                    actual={UUID(i['uuid']).int for r in report['violations'] if r['type']=='hole_clearance'
                            for i in r['items'] if i['description'].startswith(('Via','过孔'))}
                    self.assertEqual(actual,expected,(mode,stage,report['violations']))
