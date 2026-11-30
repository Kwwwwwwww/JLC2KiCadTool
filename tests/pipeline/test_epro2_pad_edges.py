from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as N
import json,os,unittest
from sexpdata import loads
from jlc2kicad_tool.kicad.kicad_document import S,nodes,one,value,write
from jlc2kicad_tool.source.epro2_design import uid
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.conversion.rules.epro2_slots import apply_slot_clearances,EDITOR
from jlc2kicad_tool.conversion.rules.epro2_pad_edges import apply_pad_edge_clearances,PAD_SCOPE,native_edge_stroke_nm
from jlc2kicad_tool.conversion.rules.epro2_outline_clearance import OUTLINE_GROUP
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from test_epro2_slots import fixture as slot_fixture


def fixture(testpoint=False):
    board,doc,model,members,areas,_=slot_fixture()
    board[:]=[n for n in board if not isinstance(n,list) or str(n[0])!='segment']
    doc.records[:]=[r for r in doc.records if r.kind!='LINE']
    base=model.rules[0].context.safeSpacing[0]
    base.content=list(map(list,base.content));base.content[12][8]=7.8
    ids=[]
    for i,(y,x,gap) in enumerate(((4,5,.17),(8,5,.14),(15,5,.14),(22,5.01,.14),(35,5,.2))):
        source_id=f'pad{i}';identity=uid(doc.uuid,'standalone pad',source_id);key=uid(identity,'pad');ids.append(key)
        row=N(kind='PAD',identifier=source_id,data=dict(layerId=12,plated=True,padType='TEST' if testpoint else 'NORMAL',
            groupId=0,padOffsetX=0,padOffsetY=0,relativeAngle=0,specialPad=[],unusedInnerLayers=[],
            defaultPad=dict(padType='ELLIPSE',width=1/.0254,height=1/.0254),
            hole=dict(holeType='ROUND',width=.6/.0254,height=.6/.0254)))
        doc.records.append(row)
        board.append(loads(f'''(footprint "PTH" (layer "F.Cu") (at {x+1+.5+gap:.6f} {y}) (uuid "{identity}")
          (attr through_hole board_only exclude_from_bom exclude_from_pos_files)
          (pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.6)
            {'(property pad_prop_testpoint)' if testpoint else ''}
            (layers "*.Cu" "*.Mask") (net "N{i}") (uuid "{key}")))'''))
    plan=PlannedRules();apply_slot_clearances(plan,board,doc,model,members,areas,EDITOR)
    return board,doc,model,areas,plan,ids


def main_edge_fixture(kind,stroke,delta):
    board,doc,model,_,_,ids=fixture()
    footprint=next(fp for fp in nodes(board,'footprint') if any(value(p,'uuid')==ids[0] for p in nodes(fp,'pad')))
    pad=nodes(footprint,'pad')[0]
    board[:]=[n for n in board if not isinstance(n,list) or str(n[0]) not in
              ('footprint','gr_circle','gr_rect','group','zone')]
    board.append(footprint)
    doc.records[:]=[r for r in doc.records if r.kind=='PAD' and r.identifier=='pad0']
    source=doc.records[0].data
    source['defaultPad'].update(width=.6/.0254,height=.6/.0254)
    source['hole'].update(width=.4/.0254,height=.4/.0254)
    one(pad,'size')[1:3]=[.6,.6];one(pad,'drill')[1]=.4
    model.rules=model.rules[:1];model.selectors=[]
    table=model.rules[0].context.safeSpacing[0]
    table.content[11][2]=0;table.content[12][11]=6
    edge_id=uid('main boundary',kind)
    if kind=='line':
        parts=[('line','(start 0 0) (end 6 0)'),('line','(start 6 0) (end 6 10)'),
               ('line','(start 6 10) (end 0 10)'),('line','(start 0 10) (end 0 0)')]
        boundary=6
    else:
        parts=[('line','(start 0 0) (end 5 0)'),('arc','(start 5 0) (mid 10 5) (end 5 10)'),
               ('line','(start 5 10) (end 0 10)'),('line','(start 0 10) (end 0 0)')]
        boundary=10
    members=[]
    for index,(shape,coords) in enumerate(parts):
        key=edge_id if index==1 else uid('frame',kind,index);members.append(key)
        board.append(loads(f'(gr_{shape} {coords} (stroke (width {stroke:.6f}) (type default)) '
                           f'(layer "Edge.Cuts") (uuid "{key}"))'))
    board.append([S('group'),OUTLINE_GROUP,[S('uuid'),uid('frame group')],[S('members'),*members]])
    one(footprint,'at')[1:3]=[round(boundary-.2-.15113-delta/1e6,6),5]
    return board,doc,model,PlannedRules(),ids[0],edge_id


class PadEdgeTests(unittest.TestCase):
    def test_native_stroke_guard_and_unrepresentable_positive_hole_floor(self):
        for width,expected in ((0,100000),(.05,50000),(.050001,50001),(-1,None),('unknown',None)):
            shape=[S('gr_line'),[S('stroke'),[S('width'),width]]]
            self.assertEqual(native_edge_stroke_nm(shape),expected)
        b,d,m,p,_,_=main_edge_fixture('line',.4,2)
        result=apply_pad_edge_clearances(p,b,d,m,{},[],EDITOR)
        self.assertTrue(any('cannot be represented' in str(x) for x in result['blocked']))
        holes=[r for r in p.rules if r['constraint']=='physical_hole_clearance']
        self.assertEqual(len(holes),1);self.assertEqual(float(holes[0]['bounds']['min']),.15113)

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_line_and_arc_hole_rounding_boundary_with_stroke(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            for kind in ('line','arc'):
                for stroke in (0,.05,.050001):
                    for delta in (-2,2):
                        with self.subTest(kind=kind,stroke=stroke,delta=delta):
                            b,d,m,p,pad_id,edge_id=main_edge_fixture(kind,stroke,delta)
                            result=apply_pad_edge_clearances(p,b,d,m,{},[],EDITOR)
                            self.assertFalse(result['blocked'])
                            folder=root/f'{kind}-{stroke}-{delta}';folder.mkdir()
                            write(folder/'project.kicad_pcb',b)
                            (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                            (folder/'project.kicad_dru').write_text(render_rules(p),encoding='utf8')
                            runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),folder/'reports')
                            runner.analyse_saved(folder,'check',parity=False,rpt=False)
                            for step in ('refill-save','reopened'):
                                data=json.loads((runner.reports/f'check-{step}.json').read_bytes())
                                self.assertFalse([v for v in data['violations'] if v['type']=='rule_invalid'])
                                holes=[v for v in data['violations'] if v['type']=='hole_clearance'
                                    and {pad_id,edge_id}<={i['uuid'] for i in v['items']}]
                                self.assertEqual(bool(holes),delta<0,(kind,stroke,delta,step))

    def test_independent_source_fields_and_geometry(self):
        b,d,m,a,p,ids=fixture();before=deepcopy(b)
        result=apply_pad_edge_clearances(p,b,d,m,{},a,EDITOR)
        self.assertFalse(result['blocked']);self.assertEqual(result['source_pads'],5)
        r=[r for r in p.rules if r.get('pad_edge_mapping')]
        self.assertEqual({tuple(v['cell']) for v in r},{(8,2),(12,8)})
        self.assertEqual({v['constraint'] for v in r},{'edge_clearance','physical_hole_clearance'})
        for fp in nodes(b,'footprint'):fp[:]=[n for n in fp if not(isinstance(n,list) and str(n[0])=='group' and n[1]==PAD_SCOPE)]
        self.assertEqual(b,before)

    def test_unknown_sources_offsets_padstacks_types_and_groups_do_not_receive_rules(self):
        for mode in ('missing','duplicate_source','duplicate_target','offset','padstack','size','source_group','target_group','editor','selector','table','unresolved','unknown_hole_limit'):
            with self.subTest(mode=mode):
                b,d,m,a,p,ids=fixture();editor=EDITOR
                pads=[pad for fp in nodes(b,'footprint') for pad in nodes(fp,'pad')]
                if mode=='missing':d.records[:]=[r for r in d.records if r.kind!='PAD']
                if mode=='duplicate_source':d.records.extend(deepcopy([r for r in d.records if r.kind=='PAD']))
                if mode=='duplicate_target':
                    for fp in nodes(b,'footprint'):fp.extend(deepcopy(nodes(fp,'pad')))
                if mode=='offset':
                    for r in d.records:
                        if r.kind=='PAD':r.data['padOffsetX']=1
                if mode=='padstack':
                    for pad in pads:pad.append(loads('(padstack (mode custom) (layer "F.Cu" (size 1 1)))'))
                if mode=='size':
                    for pad in pads:one(pad,'size')[1]=2
                if mode=='source_group':
                    for r in d.records:
                        if r.kind=='PAD':r.data['groupId']='unknown'
                if mode=='target_group':b.append([S('group'),'user',[S('uuid'),uid('user')],[S('members'),*ids]])
                if mode=='editor':editor='unknown'
                if mode=='selector':m.selectors.append(N(target_type='NET',ruleKeyValue={'SAFE':'normal'}))
                if mode=='table':m.rules[0].context.isForAll='LAYER'
                if mode=='unresolved':a=[]
                if mode=='unknown_hole_limit':m.rules[0].context.safeSpacing[0].content[12][8]=-1
                before=deepcopy(b);rules=deepcopy(p.rules)
                result=apply_pad_edge_clearances(p,b,d,m,{},a,editor)
                self.assertFalse(result['written']);self.assertEqual(b,before);self.assertEqual(p.rules,rules)

    def test_zero_copper_limit_does_not_remove_positive_drill_limit(self):
        b,d,m,a,p,ids=fixture()
        for rule in m.rules:
            row=rule.context.safeSpacing[0];row.content=list(map(list,row.content));row.content[8][2]=0
        result=apply_pad_edge_clearances(p,b,d,m,{},a,EDITOR)
        self.assertFalse(result['blocked'])
        copper=[r for r in p.rules if r.get('pad_edge_mapping') and r['constraint']=='edge_clearance']
        drill=[r for r in p.rules if r.get('pad_edge_mapping') and r['constraint']=='physical_hole_clearance']
        self.assertTrue(copper and drill);self.assertTrue(all(float(r['bounds']['min'])==0 for r in copper))
        self.assertTrue(all(float(r['bounds']['min'])>0 for r in drill))

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_main_outline_zero_copper_positive_hole_and_rule_edits(self):
        b,d,m,a,p,ids=fixture();main=nodes(b,'gr_rect')[0];main_id=uid('main outline')
        main.append([S('uuid'),main_id])
        b.append([S('group'),OUTLINE_GROUP,[S('uuid'),uid('outline group')],[S('members'),main_id]])
        area=a[0];area.update(bounds_mm=[0,38,6,40.2],source_layer_id=1,layers=['F.Cu'])
        d.records[0].data['path']=[['R',0,-38,6,2.2,0,0]]
        regional=m.rules[1].context.safeSpacing[0];regional.content=list(map(list,regional.content))
        regional.content[11][2]=0;regional.content[12][11]=12
        # An unrelated unresolved region touches the same large native
        # outline graphic. The source whole BOARD_OUTLINE is not in it.
        a.append(dict(source_id='unknown',name='unknown',source_rule_refs={'SAFE':'normal'},
                      source_layer_id=1,layers=['F.Cu'],bounds_mm=[0,0,3,3]))
        d.records.append(N(kind='REGION',identifier='unknown',data={'path':[[0,0,'L',3,0,0,3,0,0]]}))
        m.selectors.append(N(target_type='REGION',target='unknown',ruleKeyValue={'SAFE':'normal'}))
        b.append(loads(f'''(zone (net "") (layer "F.Cu") (uuid "{uid('unknown zone')}")
            (name "unknown") (hatch edge 0.5) (connect_pads (clearance 0)) (min_thickness 0.1)
            (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))
            (polygon (pts (xy 0 0) (xy 3 0) (xy 0 3))))'''))
        for fp in nodes(b,'footprint'):
            if any(value(pad,'uuid')==ids[0] for pad in nodes(fp,'pad')):one(fp,'at')[1:3]=[2,39.4]
        result=apply_pad_edge_clearances(p,b,d,m,{},a,EDITOR);self.assertEqual(len(result['blocked']),1)
        with TemporaryDirectory() as temp:
            root=Path(temp)
            for mode,expected in (('source',{'hole_clearance'}),('smaller_hole',set()),('edit_copper',{'hole_clearance','copper_edge_clearance'})):
                board=deepcopy(b);plan=deepcopy(p)
                if mode=='smaller_hole':
                    for fp in nodes(board,'footprint'):
                        for pad in nodes(fp,'pad'):
                            if value(pad,'uuid')==ids[0]:one(pad,'drill')[1]=.5
                if mode=='edit_copper':
                    for row in plan.rules:
                        if row.get('pad_edge_mapping') and row['cell']==[11,2] and row['source_scope']==area['name']:
                            row['bounds']['min']='0.25'
                folder=root/mode;folder.mkdir();write(folder/'project.kicad_pcb',board)
                (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                (folder/'project.kicad_dru').write_text(render_rules(plan),encoding='utf8')
                runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/(mode+'-reports'))
                runner.analyse_saved(folder,'check',parity=False,rpt=False)
                for step in ('refill-save','reopened'):
                    data=json.loads((runner.reports/f'check-{step}.json').read_bytes())
                    hits={v['type'] for v in data['violations'] if ids[0] in {i['uuid'] for i in v['items']}
                          and main_id in {i['uuid'] for i in v['items']}}
                    self.assertEqual(hits,expected,(mode,step))

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_circular_single_layer_region_and_quantized_hole_boundary(self):
        b,d,m,a,p,ids=fixture();area=a[0]
        area.update(bounds_mm=[3,13,7,17],source_circle_mm=[5,15,2],source_layer_id=1,layers=['F.Cu'])
        d.records[0].data['path']=[['CIRCLE',5,-15,2]]
        # Copper gap 0.17 mm, large round drill: straddle the 7.8 mil
        # source comparison cutoff at 196850 nm without changing the rule.
        result=apply_pad_edge_clearances(p,b,d,m,{},a,EDITOR);self.assertFalse(result['blocked'])
        with TemporaryDirectory() as temp:
            root=Path(temp)
            for mode,hole,expected in (('below',.946304,True),('above',.946296,False)):
                board=deepcopy(b)
                for fp in nodes(board,'footprint'):
                    for pad in nodes(fp,'pad'):
                        if value(pad,'uuid')==ids[0]:one(pad,'drill')[1]=hole
                folder=root/mode;folder.mkdir();write(folder/'project.kicad_pcb',board)
                (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                (folder/'project.kicad_dru').write_text(render_rules(p),encoding='utf8')
                runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/(mode+'-reports'))
                runner.analyse_saved(folder,'check',parity=False,rpt=False)
                for step in ('refill-save','reopened'):
                    data=json.loads((runner.reports/f'check-{step}.json').read_bytes())
                    holes={i['uuid'] for v in data['violations'] if v['type']=='hole_clearance' for i in v['items']}
                    copper={i['uuid'] for v in data['violations'] if v['type']=='copper_edge_clearance' for i in v['items']}
                    self.assertEqual(ids[0] in holes,expected,(mode,step));self.assertNotIn(ids[2],copper)

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_separate_checks_hole_offset_rule_edit_and_reopen(self):
        for testpoint in (False,True):
            b,d,m,a,p,ids=fixture(testpoint)
            result=apply_pad_edge_clearances(p,b,d,m,{},a,EDITOR);self.assertFalse(result['blocked'])
            with TemporaryDirectory() as temp:
                root=Path(temp)
                for mode,want_c,want_h in (('source',{1,3,4},set()),('hole',{1,3,4},{0,1,3}),
                        ('offset',{1,3,4},{0,1,2,3}),('edit_hole',{1,3,4},{0,1,2,3}),('edit_copper',{0,1,2,3,4},set())):
                    board=deepcopy(b);plan=deepcopy(p)
                    for fp in nodes(board,'footprint'):
                        for pad in nodes(fp,'pad'):
                            if mode=='hole':one(pad,'drill')[1]=.98
                            if mode=='offset':
                                one(fp,'at')[1]-=.3;one(pad,'drill').append([S('offset'),.3,0])
                    for row in plan.rules:
                        if not row.get('pad_edge_mapping'):continue
                        if mode=='edit_hole' and row['constraint']=='physical_hole_clearance':row['bounds']['min']='0.4'
                        if mode=='edit_copper' and row['constraint']=='edge_clearance':row['bounds']['min']='0.3'
                    folder=root/mode;folder.mkdir();write(folder/'project.kicad_pcb',board)
                    (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                    (folder/'project.kicad_dru').write_text(render_rules(plan),encoding='utf8')
                    runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/(mode+'-reports'))
                    runner.analyse_saved(folder,'check',parity=False,rpt=False)
                    for step in ('refill-save','reopened'):
                        data=json.loads((runner.reports/f'check-{step}.json').read_bytes())
                        for kind,expected in (('copper_edge_clearance',want_c),('hole_clearance',want_h)):
                            hits={i['uuid'] for v in data['violations'] if v['type']==kind for i in v['items']}
                            self.assertEqual({i for i,key in enumerate(ids) if key in hits},expected,(testpoint,mode,step,kind))
