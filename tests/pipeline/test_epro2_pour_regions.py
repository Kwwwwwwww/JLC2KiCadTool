from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID
import json,os,unittest
from sexpdata import loads
from shapely.geometry import Polygon,Point
from shapely.ops import unary_union
from jlc2kicad_tool.conversion.rules.epro2_pour_regions import apply_pour_pad_regions
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules,_matrix
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.source.epro2 import Record
from jlc2kicad_tool.kicad.kicad_document import nodes,one,value,read,write
from jlc2kicad_tool.conversion.rules.epro2_model import Selector
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from test_epro2_linear_fill_regions import filled_fixture

def fixture():
    board,doc,areas,model=filled_fixture()
    board[:]=[n for n in board if not isinstance(n,list) or str(n[0]) not in ('segment','via','group','gr_poly')]
    key=str(UUID(int=700));name='copper'
    board.append(loads(f'''(zone (net "GND") (layer "F.Cu") (uuid "{key}") (name "{name}")
      (hatch edge .5) (connect_pads yes (clearance 0)) (min_thickness .05)
      (fill yes (thermal_gap .2) (thermal_bridge_width .2) (island_removal_mode 1) (island_area_min 0))
      (polygon (pts (xy 1 1) (xy 49 1) (xy 49 29) (xy 1 29))))'''))
    for i,(x,y,layer,net) in enumerate(((15,15,'F.Cu','SIGNAL'),(25,15,'F.Cu','SIGNAL'),(5,5,'F.Cu','GND'),
                                       (20.1,18.5,'F.Cu','SIGNAL'))):
        board.append(loads(f'''(footprint "fixture" (layer "{layer}") (at {x} {y}) (uuid "{UUID(int=710+i)}")
          (pad "1" smd circle (at 0 0) (size .4 .4) (layers "{layer}" "F.Mask")
          (solder_mask_margin .05) (net "{net}") (uuid "{UUID(int=720+i)}")))'''))
    board.append(loads(f'''(footprint "pth" (layer "F.Cu") (at 15 12)
      (pad "1" thru_hole circle (at 0 0) (size .8 .8) (drill .2) (layers "*.Cu" "*.Mask")
       (net "SIGNAL") (uuid "{UUID(int=730)}")))'''))
    doc.records.append(Record('POUR','pour',90,90,dict(path=[[1,1,'L',49,1,49,29,1,29,1,1]])))
    plan=PlannedRules(pours=[dict(source_id='pour',target_uuid=key,target_name=name,target_layer='F.Cu',scoped_safe_status='WRITTEN')])
    _matrix(plan,model.rules[0],model.rules[0].context.safeSpacing[0],'F.Cu',relation='pour',pours=(name,),all_pours=(name,),scope=name)
    plan.rules[:]=[r for r in plan.rules if r['cell'] in ([7,1],[7,2],[7,3],[7,4])]
    for r in plan.rules:
        r['condition']+=' && '+' && '.join(f"({s}.Type == 'Zone' || !{s}.intersectsArea('{a['name']}'))" for a in areas for s in ('A','B'))
    return board,doc,areas,model,plan

class PourPadRegionTest(unittest.TestCase):
    def test_region_overrides_network_and_nominal_values_are_retained(self):
        b,d,a,m,p=fixture();before=deepcopy(b)
        result=apply_pour_pad_regions(p,d,m,b,a,[],lambda *args,**kw:None)
        self.assertEqual(len(result['written_rules']),12)
        self.assertEqual(b,before)
        generated=[r for r in p.rules if r.get('source_pour_pad_region')]
        self.assertEqual([r['bounds']['min'] for r in generated[:3]],['0.254000','0.101600','0.203200'])

    def test_custom_pour_or_unresolved_scopes_are_not_overridden(self):
        for mode in ('custom','unknown','inside_unknown','curve'):
            b,d,a,m,p=fixture();before=deepcopy(p.rules)
            unresolved=[]
            if mode=='custom':m.selectors.append(Selector('POUR','pour',99,2,{'SAFE':'Global'},{},{}))
            elif mode=='unknown':unresolved=[dict(type='SAFE')]
            elif mode=='inside_unknown':
                zone=next(z for z in nodes(b,'zone') if value(z,'name')=='copper')
                one(zone,'polygon')[1]=loads('(pts (xy 11 11) (xy 19 11) (xy 19 19) (xy 11 19))')
                next(r for r in d.records if r.kind=='REGION').data['path']=[['CIRCLE',0,0,20]]
            else:next(r for r in d.records if r.kind=='POUR').data['path']=[['CIRCLE',0,0,20]]
            self.assertFalse(apply_pour_pad_regions(p,d,m,b,a,unresolved,lambda *args,**kw:None)['written_rules'],mode)
            self.assertEqual(p.rules,before,mode)

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_refill_nominal_gap_and_rule_edit_survive_save_reopen(self):
        b,d,a,m,p=fixture();apply_pour_pad_regions(p,d,m,b,a,[],lambda *args,**kw:None)
        with TemporaryDirectory() as temp:
            root=Path(temp)
            for edited in (False,True):
                rules=deepcopy(p)
                if edited:
                    for r in rules.rules:
                        if r.get('source_pour_pad_region',{}).get('source_id')=='First':r['bounds']['min']='0.2'
                folder=root/str(edited);folder.mkdir()
                write(folder/'project.kicad_pcb',b)
                (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                (folder/'project.kicad_dru').write_text(render_rules(rules),encoding='utf8')
                runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/(str(edited)+'-work'))
                runner.analyse_saved(folder,'check',parity=False,rpt=False)
                for stage in ('refill-save','reopened'):
                    report=json.loads((runner.reports/f'check-{stage}.json').read_bytes())
                    self.assertFalse([r for r in report['violations'] if r['type']=='solder_mask_bridge'],report['violations'])
                pcb=read(folder/'project.kicad_pcb');zone=next(z for z in nodes(pcb,'zone') if value(z,'name')=='copper')
                copper=unary_union([Polygon([xy[1:3] for xy in one(poly,'pts')[1:]]).buffer(0) for poly in nodes(zone,'filled_polygon')])
                for center,gap in (((15,15),.2 if edited else .1016),((25,15),.254),((20.1,18.5),.254)):
                    actual=copper.distance(Point(*center))-.2
                    self.assertAlmostEqual(actual,gap,delta=.006,msg=(edited,center))
                self.assertAlmostEqual(copper.distance(Point(15,12))-.4,.2 if edited else .1016,delta=.006)

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_small_pour_same_region_and_region_without_safe(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            for mode,expected in (('small',.1016),('no-safe',.254),('copper-only',.254),('overlap',None)):
                b,d,a,m,p=fixture()
                if mode=='small':
                    zone=next(z for z in nodes(b,'zone') if value(z,'name')=='copper')
                    one(zone,'polygon')[1]=loads('(pts (xy 11 11) (xy 19 11) (xy 19 19) (xy 11 19))')
                    next(r for r in d.records if r.kind=='POUR').data['path']=[[11,11,'L',19,11,19,19,11,19,11,11]]
                    one(nodes(b,'footprint')[2],'at')[1:3]=[17,17]
                elif mode in ('no-safe','copper-only'):
                    a[0]['types']=['COPPER'];a[0]['source_rule_refs']={'COPPER':'local copper'}
                    if mode=='copper-only':a[0]['source_copper_refs']={'COPPER':'First'}
                else:
                    # The center at 15,15 belongs to both regions; it must not
                    # silently receive either candidate's value. The PTH at
                    # 15,12 remains uniquely in First and still receives 4mil.
                    a[1]['bounds_mm']=[14,14,24,20]
                    second=next(z for z in nodes(b,'zone') if value(z,'name')=='Second')
                    one(second,'polygon')[1]=loads('(pts (xy 14 14) (xy 24 14) (xy 24 20) (xy 14 20))')
                    next(r for r in d.records if r.kind=='REGION' and r.identifier=='Second').data['path']=[['R',0,0,10,6,0,0]]
                result=apply_pour_pad_regions(p,d,m,b,a,[],lambda *args,**kw:None)
                self.assertTrue(result['written_rules'])
                generated=[r for r in p.rules if r.get('source_pour_pad_region')]
                if mode=='copper-only':
                    self.assertEqual({(r['source_drc_mil'],r['source_refill_mil']) for r in result['source_drc_differences']},{(4,10)})
                if mode=='small':
                    self.assertTrue(all(r['source_pour_pad_region']['source_id']=='First' for r in generated))
                    self.assertTrue(all('enclosedByArea' in r['condition'] for r in generated))
                folder=root/mode;folder.mkdir();write(folder/'project.kicad_pcb',b)
                (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                (folder/'project.kicad_dru').write_text(render_rules(p),encoding='utf8')
                runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/(mode+'-work'))
                runner.analyse_saved(folder,'check',parity=False,rpt=False)
                pcb=read(folder/'project.kicad_pcb');zone=next(z for z in nodes(pcb,'zone') if value(z,'name')=='copper')
                copper=unary_union([Polygon([xy[1:3] for xy in one(poly,'pts')[1:]]).buffer(0) for poly in nodes(zone,'filled_polygon')])
                if expected is not None:
                    self.assertAlmostEqual(copper.distance(Point(15,15))-.2,expected,delta=.006)
                else:
                    self.assertAlmostEqual(copper.distance(Point(15,15))-.2,.2,delta=.006)
                    self.assertAlmostEqual(copper.distance(Point(15,12))-.4,.1016,delta=.006)

    def test_copper_only_unknown_mixed_or_stricter_drc_does_not_get_a_weaker_refill_rule(self):
        for mode in ('unknown','mixed','plane','stricter'):
            b,d,a,m,p=fixture();a[0]['types']=['COPPER'];a[0]['source_rule_refs']={'COPPER':'connection'}
            a[0]['source_copper_refs']={'COPPER':'First'}
            if mode=='unknown':a[0]['source_copper_refs']['COPPER']='missing'
            if mode=='mixed':a[0]['source_rule_refs']['SAFE']='First'
            if mode=='plane':a[0]['source_inner_plane_refs']={'PLANE':'First'}
            if mode=='stricter':
                for r in p.rules:r['source_mil']=2
            apply_pour_pad_regions(p,d,m,b,a,[],lambda *args,**kw:None)
            self.assertFalse([r for r in p.rules if r.get('source_pour_pad_region',{}).get('source_id')=='First'],mode)
