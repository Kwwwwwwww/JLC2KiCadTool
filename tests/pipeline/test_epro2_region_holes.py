"""Regional membership boundaries, unsupported shapes and native readback."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID
import json
import os
import unittest

from sexpdata import loads
from jlc2kicad_tool.conversion.pcb.epro2_board import _zone
from jlc2kicad_tool.conversion.pcb.epro2_geometry import pcb_xy
from jlc2kicad_tool.kicad.kicad_document import nodes, one, set_value, value, write
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules, _matrix
from jlc2kicad_tool.conversion.rules.epro2_model import Rule, RuleSet, Safe, SafeLayer, Selector
from jlc2kicad_tool.conversion.rules.epro2_region_scope import LINE_SCOPE, apply_hole_regions, membership, rectangle, straight_via_distance_window
from jlc2kicad_tool.source.epro2 import Document, Record
from jlc2kicad_tool.source.epro2_design import uid
from test_epro2_scoped_rules import BOARD


def fixture(*, curved=False, overlap=False, per_layer=False, unequal_roles=False, unknown_selector=False, unequal_default=False):
    board=loads(BOARD)
    doc=Document('PCB','region-probe',1,[])
    rules=[];areas=[];selectors=[]
    for index,(name,mil) in enumerate((('Global',10),('First',4),('Second',8))):
        matrix=tuple(tuple((9 if (unequal_roles and index==1 or unequal_default and index==0) and (i,j)==(12,5) else mil)
                           for j in range(i+1 if i<11 else i)) for i in range(13))
        rules.append(Rule('SAFE',name,index==0,index+1,Safe('mil','LAYER' if per_layer and index else 'ALL',
                           (SafeLayer(1,True,matrix,()),))))
        if not index:continue
        x=10 if index==1 or overlap else 30
        bounds=[x,10,x+10,20]
        path=[['CIRCLE',(x+5)/.0254,15/.0254,5/.0254]] if curved and index==1 else [['R',x/.0254,20/.0254,10/.0254,10/.0254,0,0]]
        record=Record('REGION',name,20+index,20+index,dict(path=path,name=name,layerId=1,prohibitType=[],regionType='CONSTRAINT'))
        doc.records.append(record)
        zone=_zone(record,lambda p:pcb_xy(p,(0,30)),['F.Cu'],'',str(UUID(int=index+100)),keepout=set())
        board.append(zone)
        areas.append(dict(name=name,source_id=name,source_layer_id=1,layers=['F.Cu'],bounds_mm=bounds,
                          types=['SAFE'],source_rule_refs={'SAFE':name},selector_line=40+index))
        selectors.append(Selector('REGION',name,40+index,2,{'SAFE':name},{},{}))
    if unknown_selector:selectors.append(Selector('NET','A',50,4,{'SAFE':'First'},{},{}))
    # inside / wholly outside / crosses boundary. Exact gap to each via is .15 mm.
    for index,(start,end,via,layer) in enumerate((
            ((11,12),(15,12),(13,12.3),'F.Cu'),
            ((25,12),(29,12),(27,12.3),'F.Cu'),
            ((19,15),(25,15),(23,15.3),'F.Cu'),
            ((11,18),(15,18),(13,18.3),'B.Cu'))):
        record=Record('LINE',f'line-{index}',60+index,60+index,dict(width=4))
        doc.records.append(record)
        key=uid(doc.uuid,'LINE',record.identifier)
        board.append(loads(f'(segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) (width 0.1)'
                          f' (layer "{layer}") (net "A") (uuid "{key}"))'))
        board.append(loads(f'(via (at {via[0]} {via[1]}) (size 0.4) (drill 0.2) (layers "F.Cu" "B.Cu")'
                          f' (net "B") (uuid "{UUID(int=index+1)}"))'))
    model=RuleSet(rules,selectors,[],[])
    plan=PlannedRules()
    _matrix(plan,rules[0],rules[0].context.safeSpacing[0],None,relation='objects',pours=(),all_pours=())
    for item in plan.rules:
        item['condition']+=' && '+ ' && '.join(f'!{side}.intersectsArea(\'{area["name"]}\')'
                                               for area in areas for side in ('A','B'))
    rejected=[]
    result=apply_hole_regions(plan,doc,model,board,areas,[],lambda kind,reason,**kw:rejected.append(dict(reason=reason,**kw)))
    return board,plan,result,rejected,doc,areas


class RegionHoleTest(unittest.TestCase):
    def test_live_control_points_and_center_predicates_keep_geometry_and_floor(self):
        board,plan,result,_,doc,areas=fixture()
        self.assertEqual(result['straight_track_count'],4)
        self.assertEqual(len(result['written_rules']),21)
        groups=nodes(board,'group')
        self.assertEqual(groups[0][1],LINE_SCOPE)
        self.assertEqual(set(one(groups[0],'members')[1:]),{uid(doc.uuid,'LINE',f'line-{i}') for i in range(4)})
        self.assertTrue(all(value(s,'width')==.1 for s in nodes(board,'segment')))
        expr=membership(areas[0],'A')
        for name in ('Start_X','End_Y','Position_X','Via_Type','memberOfGroup'):
            self.assertIn(name,expr)
        self.assertIn("A.Layer == 'F.Cu'",expr)
        self.assertNotIn('intersectsArea',expr)
        native=[r for r in plan.rules if r.get('source_region_membership')]
        self.assertEqual([r['bounds']['min'] for r in native[:3]],['0.254000','0.101600','0.203200'])

    def test_reject_unknown_shape_overlap_layer_table_and_selector(self):
        for options in (dict(curved=True),dict(overlap=True),dict(per_layer=True),dict(unknown_selector=True)):
            with self.subTest(options=options):
                _,plan,result,issues,_,_=fixture(**options)
                self.assertTrue(issues)
                emitted=[r for r in plan.rules if r.get('source_region_membership')]
                if options.get('curved'):
                    self.assertEqual(result['supported_regions'],['Second'])
                    self.assertTrue(all("intersectsArea('First')" in r['condition'] for r in emitted))
                else:self.assertFalse(emitted)

    def test_unequal_drilled_roles_do_not_leak_from_another_region(self):
        _,plan,_,issues,_,_=fixture(unequal_roles=True)
        self.assertTrue(issues)
        self.assertEqual({r['cell'][1] for r in plan.rules if r.get('source_region_membership')},{0,1,3})

    def test_bad_rectangle_fields_are_not_guessed(self):
        for path in ([],[['R',0,0,1,1,1,0]],[['R',0,0,1,1,0,90]],
                     [['R',0,0,float('nan'),1,0,0]],[['R',0,0,-1,1,0,0]]):
            self.assertFalse(rectangle(Record('REGION','x',1,1,{'path':path})))
        self.assertFalse(rectangle(None))

    def test_unequal_default_drilled_roles_are_also_rejected(self):
        _,plan,_,issues,_,_=fixture(unequal_default=True)
        self.assertEqual({r['cell'][1] for r in plan.rules if r.get('source_region_membership')},{0,1,3})
        self.assertFalse(any(r.get('cell') in ([12,2],[12,4],[12,5]) for r in plan.rules))

    def test_distance_units_and_unsupported_limits(self):
        window=straight_via_distance_window(4)
        self.assertEqual(window['source_cutoff_nm'],100330)
        self.assertEqual(window['native_min_nm'],100830)
        self.assertEqual(straight_via_distance_window(6.9)['source_bucket'],69)
        for value_ in (0,-1,float('nan'),float('inf'),True,'4',.01,100000):
            self.assertIsNone(straight_via_distance_window(value_))

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_source_rounding_boundary_nm_through_native_drc(self):
        board,plan,_,_,_,_=fixture()
        gaps=[.100329,.100330,.100331,.100775]
        for i,(segment,via,gap) in enumerate(zip(nodes(board,'segment'),nodes(board,'via'),gaps)):
            y=11+2*i
            set_value(segment,'start',11,y);set_value(segment,'end',15,y);set_value(segment,'layer','F.Cu')
            set_value(via,'at',13,round(y+.15+gap,6))
        with TemporaryDirectory() as temp:
            root=Path(temp);project=root/'native';project.mkdir()
            write(project/'project.kicad_pcb',board)
            (project/'project.kicad_pro').write_text(json.dumps({'board':{'design_settings':{'rules':{}}}}),encoding='utf8')
            (project/'project.kicad_dru').write_text(render_rules(plan),encoding='utf8')
            runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/'work')
            report=runner.analyse_saved(project,'boundary',parity=False,rpt=False)
            errors={UUID(i['uuid']).int for r in report['violations'] if r['type']=='hole_clearance'
                    for i in r['items'] if i['description'].startswith(('Via','过孔'))}
            self.assertEqual(errors,{1},report['violations'])

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_holes_crossing_edges_and_value_edit_survive_save_reopen(self):
        board,plan,_,_,_,_=fixture()
        settings={'meta':{'filename':'project.kicad_pro','version':1},'board':{'design_settings':{'rules':{}}}}
        with TemporaryDirectory() as temp:
            root=Path(temp)
            for mode,expected in (('original',{2,3}),('edited',{1,2,3,4})):
                project=root/mode;project.mkdir()
                candidate=deepcopy(plan)
                if mode=='edited':
                    for row in candidate.rules:
                        if row.get('source_region_membership') and row['source_rule']=='First':row['bounds']['min']='0.3'
                write(project/'project.kicad_pcb',board)
                (project/'project.kicad_pro').write_text(json.dumps(settings),encoding='utf8')
                (project/'project.kicad_dru').write_text(render_rules(candidate),encoding='utf8')
                runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/(mode+'-work'))
                runner.analyse_saved(project,'check',parity=False,rpt=False)
                for stage in ('refill-save','reopened'):
                    report=json.loads((runner.reports/f'check-{stage}.json').read_bytes())
                    errors={UUID(i['uuid']).int for r in report['violations'] if r['type']=='hole_clearance'
                            for i in r['items'] if i['description'].startswith(('Via','过孔'))}
                    self.assertEqual(errors,expected,(mode,stage,report['violations']))
