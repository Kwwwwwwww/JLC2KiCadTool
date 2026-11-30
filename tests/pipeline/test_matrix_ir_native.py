"""Opt-in original KiCad proof: dynamic movement, layer, priority, save/reopen."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as N
import json, os, unittest
from sexpdata import loads
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules, _matrix
from jlc2kicad_tool.conversion.rules.matrix_ir import compile_matrices, guard
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.kicad.kicad_document import write, nodes, value, one
from jlc2kicad_tool.source.epro2_design import expr, uid
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner


def fixture():
    board=loads('''(kicad_pcb (version 20260206) (generator pcbnew) (general (thickness 1.6))
      (paper "A4") (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
      (gr_rect (start 0 0) (end 40 40) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts"))
      (zone (net "") (layer "F.Cu") (uuid "a5d8e351-9e39-4eb3-8406-58d2f8bf3da1") (name "scope")
        (hatch edge 0.5) (connect_pads (clearance 0.1)) (min_thickness 0.1)
        (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))
        (polygon (pts (xy 5 5) (xy 15 5) (xy 15 20) (xy 5 20)))))''')
    for side in range(2):
        board.append(expr('segment',expr('start',8,10+side*.4),expr('end',10,10+side*.4),expr('width',.2),
            expr('layer','F.Cu'),expr('net',f'N{side}'),expr('uuid',uid('matrix-probe','track',str(side)))))
    plan=PlannedRules()
    rule=N(kind='SAFE',name='fixture',line=1)
    _matrix(plan,rule,N(layerId=1,content=[[.4/.0254]*(i+1) for i in range(13)]),'F.Cu',
            relation='objects',pours=(),all_pours=())
    plan.rules=[r for r in plan.rules if r['constraint']=='clearance' and max(r['cell'])<=6]
    for row in plan.rules:guard(row,"A.intersectsArea('scope') && B.intersectsArea('scope')")
    fallback=deepcopy(plan.rules[0]);fallback.update(name='fallback',condition=None,layer=None,bounds={'min':'0.1'})
    fallback.pop('matrix_ir',None)
    plan.rules.insert(0,fallback)
    return board,plan


@unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
class MatrixNativeTest(unittest.TestCase):
    def test_moving_pair_across_region_and_layer_preserves_priority_after_reopen(self):
        with TemporaryDirectory() as temp:
            root=Path(temp);board,plan=fixture();compiled=deepcopy(plan)
            self.assertGreater(compile_matrices(compiled)['removed_rules'],20)
            results=[]
            for label,current in (('expanded',plan),('compiled',compiled)):
                project=root/label;project.mkdir()
                (project/'project.kicad_pro').write_text(json.dumps({'board':{'design_settings':{'rules':{'min_clearance':.05}}}}))
                runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/(label+'-work'))
                found=[]
                for state in ('inside','outside','other-layer','override','changed-value'):
                    b=deepcopy(board);p=deepcopy(current)
                    for track in nodes(b,'segment'):
                        if state=='outside':
                            one(track,'start')[1]+=12;one(track,'end')[1]+=12
                        if state=='other-layer':one(track,'layer')[1]='B.Cu'
                    if state=='override':
                        r=deepcopy(p.rules[0]);r.update(name='priority exception',condition="A.Type == 'Track' && B.Type == 'Track'",bounds={'min':'0.15'})
                        p.rules.append(r)
                    if state=='changed-value':
                        for r in p.rules[1:]:r['bounds']['min']='0.15'
                    write(project/'project.kicad_pcb',b)
                    (project/'project.kicad_dru').write_text(render_rules(p),encoding='utf8')
                    raw=runner.analyse_saved(project,state,parity=False,rpt=False)
                    pairs=sorted(tuple(sorted(i['uuid'] for i in v['items'])) for v in raw['violations'] if v['type']=='clearance')
                    found.append(pairs)
                self.assertTrue(found[0]);self.assertEqual(found[1:],[[],[],[],[]])
                results.append(found)
            self.assertEqual(*results)
