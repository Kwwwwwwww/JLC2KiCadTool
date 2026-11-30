from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as N
from uuid import UUID
import json,os,unittest
from sexpdata import loads

from jlc2kicad_tool.conversion.pcb.epro2_geometry import pcb_xy,primitives,mil
from jlc2kicad_tool.kicad.kicad_document import S,nodes,one,value,write
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.conversion.rules.epro2_gui import render_graphical_rules
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules
from jlc2kicad_tool.conversion.rules.epro2_rect_slots import apply_rect_slot_clearances
from jlc2kicad_tool.conversion.rules.epro2_slots import EDITOR
from jlc2kicad_tool.conversion.rules.epro2_via_scope import VIA_SCOPE
from jlc2kicad_tool.source.epro2_design import uid


def fixture(full=False,width=1):
    def rule(name,c,h,default):
        content=[[6 for _ in range(i+1)] for i in range(13)];content[8][5]=c;content[12][8]=h
        return N(kind='SAFE',name=name,line=10,default=default,
                 context=N(isForAll='ALL',safeSpacing=[N(layerId=1,isOpen=True,content=content)]))
    model=N(rules=[rule('normal',6,6.9,True),rule('fine',4,10,False),rule('coarse',6,4,False)],selectors=[])
    doc=N(uuid='rect document',records=[]);areas=[];offset=(0,40)
    for i,(kind,name,bounds,layer) in enumerate((('fine','fine area',[3,8,6,18],1),('coarse','coarse area',[6.1,9.5,8,10.05],12))):
        x0,y0,x1,y1=bounds;key=f'area{i}'
        doc.records.append(N(kind='REGION',identifier=key,data={'path':[['R',x0/.0254,(40-y0)/.0254,(x1-x0)/.0254,(y1-y0)/.0254,0,0]]}))
        areas.append(dict(source_id=key,name=name,source_rule_refs={'SAFE':kind},source_layer_id=layer,
                          layers=['F.Cu'] if layer==1 else ['F.Cu','B.Cu'],bounds_mm=bounds))
        model.selectors.append(N(target_type='REGION',target=key,ruleKeyValue={'SAFE':kind}))
    for i,kind in ((1,'TOP'),(2,'BOTTOM')):
        doc.records.append(N(kind='LAYER',identifier=('LAYER',i),data={'use':True,'layerType':kind}))
    board=loads(f'''(kicad_pcb (version 20260206) (generator pcbnew) (general (thickness 1.6))
        (paper "A4") (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
        (gr_rect (start 0 0) (end 20 40) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts") (uuid "{UUID(int=1000)}")))''')
    cases=[(3,6.3378,4,8,True),(27,6.3378,28,13,True),(9,6.3178,10,8,True),
           (17,6.22,16.78,8,True),(33,6.3378,34,8,False)]
    if not full:cases=cases[:1]
    ids=[];edge_ids=[]
    for i,(top,x,y,hole,known) in enumerate(cases):
        identity=f'slot{i}';path=[['R',4/.0254,(40-top)/.0254,2/.0254,2/.0254,0,0]]
        row=N(kind='FILL',identifier=identity,line=100+i,data=dict(path=path,layerId=12,width=width,groupId=0,
                netName='',fillStyle='SOLID',isBridgingCopper=False))
        doc.records.append(row);row_ids=[]
        for j,(_,a,b,_) in enumerate(primitives(path[0],close=True)):
            a,b=pcb_xy(a,offset),pcb_xy(b,offset);key=uid(uid(doc.uuid,'FILL',identity),j);row_ids.append(key)
            board.append(loads(f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width {mil(width)}) (type default)) (layer "Edge.Cuts") (uuid "{key}"))'))
        edge_ids.append(row_ids)
        key=uid(doc.uuid,'VIA',f'via{i}');ids.append(key)
        if known:doc.records.append(N(kind='VIA',identifier=f'via{i}',data=dict(viaType='NORMAL',viaDiameter=14,
                                      holeDiameter=hole,unusedInnerLayers=[],groupId=0)))
        board.append(loads(f'(via (at {x} {y}) (size .3556) (drill {mil(hole)}) (layers "F.Cu" "B.Cu") (net "N{i}") (uuid "{key}"))'))
    return board,doc,model,areas,offset,ids,edge_ids


def apply(b,d,m,a,offset,editor=EDITOR):
    plan=PlannedRules();report=apply_rect_slot_clearances(plan,b,d,m,a,editor,{},offset)
    return plan,report


def graphical(plan):
    return render_graphical_rules(plan.rules,dict(rules=[],selectors=[],pours=[],board_constraints=[],row_types=[]))[0]


class RectSlotTest(unittest.TestCase):
    def test_no_circular_slot_required_and_manufacturing_nodes_unchanged(self):
        b,d,m,a,off,ids,edges=fixture(True);before=deepcopy(b)
        plan,report=apply(b,d,m,a,off)
        self.assertFalse(report['blocked']);self.assertEqual(len(report['slots']),5)
        self.assertEqual(report['source_vias'],4)
        self.assertEqual([n for n in b if not isinstance(n,list) or str(n[0])!='group'],before)
        self.assertTrue(any(g[1]==VIA_SCOPE for g in nodes(b,'group')))
        mapped=[r for r in plan.rules if r.get('rect_slot_mapping')]
        self.assertEqual({r['constraint'] for r in mapped},{'edge_clearance','physical_hole_clearance'})
        self.assertEqual(report['slots'][2]['whole_slot_regions'],['fine area'])
        self.assertEqual(report['slots'][3]['whole_slot_regions'],[])
        mixed=[r for r in mapped if r['rect_slot_mapping']['source_id']=='slot2' and r['source_scope']=='coarse area']
        self.assertEqual({r['constraint']:r['source_mil'] for r in mixed},{'edge_clearance':6,'physical_hole_clearance':10})
        guards=[r for r in plan.rules if r['constraint']=='assertion']
        self.assertEqual(len(guards),20)
        self.assertTrue(all(r['status']=='TARGET_MAPPING_GUARD' for r in guards))
        self.assertIn('(constraint assertion "',render_rules(plan))

    def test_unknown_or_mismatched_inputs_do_not_get_rules_or_mutations(self):
        for mode in ('editor','radius','rotation','group','net','width','target','duplicate','missing_edge','source_duplicate',
                     'source_via_duplicate','target_via_duplicate','blind','micro','padstack','selector','layers','unknown_hole',
                     'unrepresentable_positive_hole'):
            with self.subTest(mode=mode):
                b,d,m,a,off,ids,edges=fixture();editor=EDITOR
                source=next(r for r in d.records if r.kind=='FILL');via=next(r for r in d.records if r.kind=='VIA')
                line=nodes(b,'gr_line')[0];target=nodes(b,'via')[0]
                if mode=='editor':editor='unknown'
                if mode=='radius':source.data['path'][0][-1]=1
                if mode=='rotation':source.data['path'][0][-2]=90
                if mode=='group':source.data['groupId']='unresolved'
                if mode=='net':source.data['netName']='unexpected'
                if mode=='width':one(one(line,'stroke'),'width')[1]=.1
                if mode=='target':one(line,'start')[1]+=.000001
                if mode=='duplicate':b.append(deepcopy(line))
                if mode=='missing_edge':b.remove(line)
                if mode=='source_duplicate':d.records.append(deepcopy(source))
                if mode=='source_via_duplicate':d.records.append(deepcopy(via))
                if mode=='target_via_duplicate':b.append(deepcopy(target))
                if mode=='blind':via.data['viaType']='BLIND'
                if mode=='micro':target.insert(1,S('micro'))
                if mode=='padstack':target.append(loads('(padstack (mode custom) (layer "F.Cu" (size .4)))'))
                if mode=='selector':m.selectors.append(N(target_type='NET',target='N',ruleKeyValue={'SAFE':'fine'}))
                if mode=='layers':m.rules[0].context.isForAll='LAYER'
                if mode=='unknown_hole':m.rules[0].context.safeSpacing[0].content[12][8]=-1
                if mode=='unrepresentable_positive_hole':
                    source.data['width']=40
                    for edge in nodes(b,'gr_line'):one(one(edge,'stroke'),'width')[1]=mil(40)
                before=deepcopy(b);plan,report=apply(b,d,m,a,off,editor)
                self.assertFalse(report['written']);self.assertFalse(plan.rules);self.assertEqual(b,before)

    def test_existing_verified_via_scope_reuse_and_conflict_guard(self):
        from jlc2kicad_tool.conversion.rules.epro2_via_scope import normal_via_scope
        for conflict in (False,True):
            b,d,m,a,off,ids,edges=fixture();valid,group,blocked=normal_via_scope(b,d,{})
            self.assertFalse(blocked);b.append(group)
            if conflict:one(nodes(b,'via')[0],'size')[1]=.4
            before=deepcopy(b);plan,report=apply(b,d,m,a,off)
            self.assertEqual(bool(report['written']),not conflict)
            self.assertEqual(sum(g[1]==VIA_SCOPE for g in nodes(b,'group')),1)
            if conflict:self.assertEqual(b,before)

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_independent_values_regions_edits_and_geometry_guard(self):
        b,d,m,a,off,ids,edges=fixture(True);plan,report=apply(b,d,m,a,off)
        self.assertFalse(report['blocked'])
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            for mode,expected_c,expected_h,expected_guard in (
                ('source',{2,3,4},{1,2},False),('edit_copper',{0,2,3,4},{1,2},False),
                ('edit_hole',{2,3,4},{0,1,2},False),('edit_hole_size',{2,3,4},{0,1,2},False),
                ('move_slot',{2,3,4},{1,2},True),('move_via',{3,4},{1,2},False)):
                board=deepcopy(b);rules=deepcopy(plan)
                if mode in ('edit_copper','edit_hole'):
                    kind='edge_clearance' if mode=='edit_copper' else 'physical_hole_clearance'
                    for r in rules.rules:
                        if r.get('rect_slot_mapping',{}).get('source_id')=='slot0' and r['constraint']==kind:r['bounds']['min']='0.3'
                if mode=='edit_hole_size':one(nodes(board,'via')[0],'drill')[1]=.3302
                if mode=='move_slot':one(nodes(board,'gr_line')[0],'start')[1]+=.000001
                if mode=='move_via':one(nodes(board,'via')[2],'at')[2]=10.1 # outside coarse, same gap to the slot; fine slot scope remains
                folder=root/mode;folder.mkdir();write(folder/'project.kicad_pcb',board)
                (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                (folder/'project.kicad_dru').write_text(graphical(rules),encoding='utf8')
                runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/(mode+'-work'))
                runner.analyse_saved(folder,'check',parity=False,rpt=False)
                for step in ('refill-save','reopened'):
                    raw=json.loads((runner.reports/f'check-{step}.json').read_bytes())
                    def hits(kind):
                        touched={i['uuid'] for r in raw['violations'] if r['type']==kind for i in r['items']}
                        return {i for i,key in enumerate(ids) if key in touched}
                    self.assertEqual(hits('copper_edge_clearance'),expected_c,(mode,step,raw['violations']))
                    self.assertEqual(hits('hole_clearance'),expected_h,(mode,step,raw['violations']))
                    self.assertEqual(any('assertion' in r['type'] for r in raw['violations']),expected_guard,(mode,step,raw['violations']))

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_hole_rounding_boundary_and_stroke(self):
        for source_width in (0,1,1.00004):
            for delta in (-2,2):
                b,d,m,a,off,ids,edges=fixture(width=source_width)
                for rule in m.rules:rule.context.safeSpacing[0].content[8][5]=0
                # Native target coordinates in 1 nm units on either side of the
                # verified source 6.9 mil comparison cutoff, before line stroke.
                one(nodes(b,'via')[0],'at')[1]=6+.1016+.17399+delta/1e6
                plan,report=apply(b,d,m,a,off);self.assertFalse(report['blocked'])
                with TemporaryDirectory() as tmp:
                    folder=Path(tmp);write(folder/'project.kicad_pcb',b)
                    (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                    (folder/'project.kicad_dru').write_text(graphical(plan),encoding='utf8')
                    runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),folder/'work')
                    runner.analyse_saved(folder,'check',parity=False,rpt=False)
                    for step in ('refill-save','reopened'):
                        raw=json.loads((runner.reports/f'check-{step}.json').read_bytes())
                        self.assertEqual(any(v['type']=='hole_clearance' for v in raw['violations']),delta<0,(source_width,delta,step,raw['violations']))
