from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID
import os,unittest
from sexpdata import loads
from jlc2kicad_tool.conversion.rules.epro2_distance import apply_copper_distance_comparison,EDITOR
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules
from jlc2kicad_tool.kicad.kicad_document import write
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner

def plan():
    base={'type':'SAFE','constraint':'clearance','cell':[0,0],'source_mil':4,'bounds':{'min':'0.101600'},
          'name':'copper','source_rule':'source','source_line':1,'field':'safeSpacing','layer':None,
          'condition':"A.Type == 'Track' && B.Type == 'Track'"}
    rows=[]
    for n,change in enumerate(({},dict(cell=[7,0]),dict(cell=[9,0]),dict(constraint='hole_clearance',cell=[12,0]),
                                dict(type='DIFFER_ENTAIL'),dict(source_mil=0,bounds={'min':'0.000000'}))):
        rows.append({**deepcopy(base),**change,'name':f'case{n}'})
    return PlannedRules(rules=rows)

class CopperComparisonTest(unittest.TestCase):
    def test_only_resolved_ordinary_matrix_cells_change_and_pass_is_idempotent(self):
        p=plan();before=deepcopy(p.rules)
        result=apply_copper_distance_comparison(p,EDITOR)
        self.assertEqual(result['written'],['case0'])
        self.assertEqual(p.rules[0]['bounds'],{'min':'0.100830'})
        self.assertEqual(p.rules[0]['condition'],before[0]['condition'])
        self.assertEqual(p.rules[1:],before[1:])
        self.assertFalse(apply_copper_distance_comparison(p,EDITOR)['written'])

    def test_unknown_editor_or_modified_limits_do_not_get_a_guessed_tolerance(self):
        p=plan();before=deepcopy(p.rules)
        self.assertFalse(apply_copper_distance_comparison(p,'unknown')['enabled'])
        self.assertEqual(p.rules,before)
        p.rules[0]['bounds']['min']='0.2'
        result=apply_copper_distance_comparison(p,EDITOR)
        self.assertEqual(len(result['blocked']),1)
        self.assertEqual(p.rules[0]['bounds']['min'],'0.2')

    def test_resolved_differential_copper_only_keeps_router_gap_and_unknown_rules(self):
        p=plan();base=deepcopy(p.rules[0])
        base.update(type='DIFFER_ENTAIL',source_differential_gap_mil=6,
                    bounds={'min':'0.152400'},name='pair copper')
        router=deepcopy(base);router.update(name='router',constraint='diff_pair_gap',
                                            bounds={'min':'0.152400','opt':'0.177800'})
        p.rules=[base,router,*p.rules]
        before=deepcopy(p.rules)
        result=apply_copper_distance_comparison(p,EDITOR)
        self.assertEqual(set(result['written']),{'pair copper','case0'})
        self.assertEqual(p.rules[0]['bounds'],{'min':'0.151630'})
        self.assertEqual(p.rules[0]['source_distance_comparison']['source_cutoff_nm'],151130)
        self.assertEqual(p.rules[1],before[1])
        self.assertEqual(p.rules[3:],before[3:])

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_differential_boundary_layer_and_net_scope(self):
        with TemporaryDirectory() as temp:
            root=Path(temp);folder=root/'pair';folder.mkdir()
            p=plan();p.rules=p.rules[:1]
            p.rules[0].update(type='DIFFER_ENTAIL',name='pair copper',source_differential_gap_mil=6,
                bounds={'min':'0.152400'},layer='F.Cu',
                condition="AB.isCoupledDiffPair() && A.Type == 'Track' && B.Type == 'Track'")
            apply_copper_distance_comparison(p,EDITOR)
            (folder/'project.kicad_dru').write_text(render_rules(p),encoding='utf8')
            board=loads('''(kicad_pcb (version 20260206) (generator pcbnew) (general (thickness 1.6))
              (paper "A4") (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
              (gr_rect (start 0 0) (end 20 20) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts")))''')
            for i,gap in enumerate((.151129,.151130,.151600,.151600,.151600)):
                for j,y in enumerate((2+3*i,round(2+3*i+.1+gap,6))):
                    layer='B.Cu' if i==3 else 'F.Cu'
                    net=f'PAIR{i}_'+('P' if j==0 else 'N') if i<4 else f'UNRELATED{j}'
                    board.append(loads(f'(segment (start 2 {y}) (end 8 {y}) (width 0.1) (layer "{layer}")'
                                       f' (net "{net}") (uuid "{UUID(int=100+i*2+j)}"))'))
            write(folder/'project.kicad_pcb',board)
            (folder/'project.kicad_pro').write_text('{"board":{"design_settings":{"rules":{"min_clearance":0.2}}}}',encoding='utf8')
            runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/'work')
            runner.analyse_saved(folder,'pair',parity=False,rpt=False)
            import json
            for stage in ('refill-save','reopened'):
                report=json.loads((runner.reports/f'pair-{stage}.json').read_bytes())
                actual={(UUID(i['uuid']).int-100)//2 for v in report['violations'] if v['type']=='clearance' for i in v['items']}
                self.assertEqual(actual,{0,3,4},(stage,report['violations']))

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_drc_boundary_and_nominal_negative_control(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            for rounded,expected in ((False,{0,1,2}),(True,{0})):
                folder=root/str(rounded);folder.mkdir()
                p=plan();p.rules=p.rules[:1]
                if rounded:apply_copper_distance_comparison(p,EDITOR)
                board=loads('''(kicad_pcb (version 20260206) (generator pcbnew) (general (thickness 1.6))
                  (paper "A4") (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
                  (gr_rect (start 0 0) (end 20 20) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts")))''')
                for i,gap in enumerate((.100329,.100330,.100775,.101600)):
                    for j,y in enumerate((2+3*i,round(2+3*i+.1+gap,6))):
                        board.append(loads(f'(segment (start 2 {y}) (end 8 {y}) (width 0.1) (layer "F.Cu") (net "N{j}") (uuid "{UUID(int=100+i*2+j)}"))'))
                write(folder/'project.kicad_pcb',board)
                (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                (folder/'project.kicad_dru').write_text(render_rules(p),encoding='utf8')
                runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/(str(rounded)+'-work'))
                report=runner.analyse_saved(folder,'copper',parity=False,rpt=False)
                actual={(UUID(i['uuid']).int-100)//2 for v in report['violations'] if v['type']=='clearance' for i in v['items']}
                self.assertEqual(actual,expected)
