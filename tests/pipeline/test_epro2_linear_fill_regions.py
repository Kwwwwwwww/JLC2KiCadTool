from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID
import json,os,unittest
from sexpdata import loads
from jlc2kicad_tool.kicad.kicad_document import S,nodes,one,value,write
from jlc2kicad_tool.conversion.rules.epro2_map import FILL_GROUP,PlannedRules,_matrix
from jlc2kicad_tool.conversion.rules.epro2_region_scope import LINE_SCOPE,LINEAR_FILL_SCOPE,apply_hole_regions,_linear_fill_scope
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.source.epro2 import Record
from jlc2kicad_tool.source.epro2_design import uid
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from test_epro2_region_holes import fixture

def filled_fixture():
    board,_,_,_,doc,areas=fixture()
    board[:]=[n for n in board if not isinstance(n,list) or str(n[0]) not in ('segment','via','group')]
    keys=[]
    for i,(x0,y0,x1,y1,vx,vy,layer) in enumerate((
        (11,11,15,12,13,12.25,'F.Cu'),
        (19,14,23,15,22,15.25,'F.Cu'),
        (15,19,19.9,20,20.15,19.5,'B.Cu'),
        (11,17,15,18,13,18.25,'F.Cu'),
        (31,11,35,12,33,12.325,'F.Cu'))):
        identifier=f'fill-{i}';key=uid(doc.uuid,'FILL',identifier);keys.append(key)
        source=[[x0,y0,'L',x1,y0,x1,y1,x0,y1,x0,y0]]
        doc.records.append(Record('FILL' if i!=3 else 'TEARDROP',identifier,100+i,100+i,
                           dict(path=source,fillStyle='SOLID',netName='A',isBridgingCopper=False)))
        board.append(loads(f'(gr_poly (pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1}))'
                           f' (stroke (width 0) (type default)) (fill yes) (layer "{layer}") (net "A") (uuid "{key}"))'))
        board.append(loads(f'(via (at {vx} {vy}) (size .4) (drill .2) (layers "F.Cu" "B.Cu")'
                           f' (net "B") (uuid "{UUID(int=i+1)}"))'))
    board.append([S('group'),FILL_GROUP,[S('uuid'),str(UUID(int=500))],[S('members'),*keys]])
    # Reuse the three verified SAFE contexts without applying any rules yet.
    from jlc2kicad_tool.conversion.rules.epro2_model import Rule,RuleSet,Safe,SafeLayer,Selector
    rules=[]
    for i,(name,mil) in enumerate((('Global',10),('First',4),('Second',8))):
        matrix=tuple(tuple(mil for j in range(i+1 if i<11 else i)) for i in range(13))
        rules.append(Rule('SAFE',name,i==0,i+1,Safe('mil','ALL',(SafeLayer(1,True,matrix,()),))))
    model=RuleSet(rules,[Selector('REGION',a['source_id'],a['selector_line'],2,a['source_rule_refs'],{}, {}) for a in areas],[],[])
    return board,doc,areas,model

def mapped():
    board,doc,areas,model=filled_fixture();plan=PlannedRules()
    _matrix(plan,model.rules[0],model.rules[0].context.safeSpacing[0],None,relation='objects',pours=(),all_pours=())
    for rule in plan.rules:
        rule['condition']+=' && '+' && '.join(f"!{side}.intersectsArea('{a['name']}')" for a in areas for side in ('A','B'))
    result=apply_hole_regions(plan,doc,model,board,areas,[],lambda *a,**kw:None)
    return board,plan,result

class LinearFillRegionsTest(unittest.TestCase):
    def test_subset_group_preserves_source_fixed_copper_parent(self):
        board,plan,result=mapped()
        self.assertEqual(result['linear_fill_count'],4)
        subset=next(g for g in nodes(board,'group') if g[1]==LINEAR_FILL_SCOPE)
        parent=next(g for g in nodes(board,'group') if g[1]==FILL_GROUP)
        self.assertIn(value(subset,'uuid'),one(parent,'members'))
        self.assertFalse(set(one(subset,'members')[1:]) & set(one(parent,'members')[1:]))
        self.assertEqual(len([r for r in plan.rules if r.get('cell')==[12,6] and r.get('source_region_membership')]),3)

    def test_curves_unclassified_conflicting_group_and_nonzero_stroke_remain_unmapped(self):
        for mode in ('curve','unknown','group','stroke'):
            board,doc,_,_=filled_fixture()
            if mode=='curve':
                for r in doc.records:
                    if r.kind=='FILL':r.data['path']=[['CIRCLE',0,0,1]]
            elif mode=='unknown':doc.records[:]=[r for r in doc.records if r.kind!='FILL']
            elif mode=='group':
                keys=one(next(g for g in nodes(board,'group') if g[1]==FILL_GROUP),'members')[1:]
                board.append([S('group'),'conflict',[S('uuid'),str(UUID(int=501))],[S('members'),*keys]])
            else:
                for n in nodes(board,'gr_poly'):one(one(n,'stroke'),'width')[1]=.1
            before=deepcopy(board)
            self.assertFalse(_linear_fill_scope(doc,board),mode)
            self.assertEqual(board,before,mode)

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_scope_movement_value_edit_save_and_reopen(self):
        board,plan,_=mapped()
        with TemporaryDirectory() as temp:
            root=Path(temp)
            for mode,expected in (('original',{2,3,4}),('edited',{1,2,3,4}),('moved',{1,2,3,4})):
                candidate=deepcopy(plan);pcb=deepcopy(board)
                if mode=='edited':
                    for r in candidate.rules:
                        if r.get('source_region_membership') and r.get('cell')==[12,6] and r['source_rule']=='First':
                            r['bounds']['min']='0.3'
                if mode=='moved':
                    for xy in one(nodes(pcb,'gr_poly')[0],'pts')[1:]:xy[1]+=12
                    one(nodes(pcb,'via')[0],'at')[1]+=12
                folder=root/mode;folder.mkdir()
                write(folder/'project.kicad_pcb',pcb)
                (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                (folder/'project.kicad_dru').write_text(render_rules(candidate),encoding='utf8')
                runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/(mode+'-work'))
                runner.analyse_saved(folder,'check',parity=False,rpt=False)
                for stage in ('refill-save','reopened'):
                    report=json.loads((runner.reports/f'check-{stage}.json').read_bytes())
                    actual={UUID(i['uuid']).int for r in report['violations'] if r['type']=='hole_clearance'
                            for i in r['items'] if i['description'].startswith(('Via','过孔'))}
                    self.assertEqual(actual,expected,(mode,stage,report['violations']))
