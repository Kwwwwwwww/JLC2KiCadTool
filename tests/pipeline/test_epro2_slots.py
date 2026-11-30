from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as N
from uuid import UUID
import os,unittest
from sexpdata import loads
from jlc2kicad_tool.conversion.rules.epro2_slots import apply_slot_clearances,EDITOR,SLOT_SCOPE
from jlc2kicad_tool.conversion.rules.epro2_map import PlannedRules,LINE_GROUP
from jlc2kicad_tool.conversion.rules.epro2_region_scope import LINEAR_FILL_SCOPE
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.kicad.kicad_document import nodes,one,value,write
from jlc2kicad_tool.source.epro2_design import uid
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner


def fixture():
    def rule(name,limit,default):
        matrix=tuple(tuple(limit for _ in range(i+1)) for i in range(13))
        return N(kind='SAFE',name=name,line=10 if default else 20,default=default,
                 context=N(isForAll='ALL',safeSpacing=[N(layerId=1,isOpen=True,content=matrix)]))
    base=rule('normal',6,True);regional=rule('fine',4,False)
    model=N(rules=[base,regional],selectors=[N(target_type='REGION',target='region',ruleKeyValue={'SAFE':'fine'})])
    doc=N(uuid='document',records=[N(kind='REGION',identifier='region',data={'path':[['R',0,0,6,19,0,0]]})])
    area=dict(source_id='region',name='fine area',source_rule_refs={'SAFE':'fine'},source_layer_id=12,
              layers=['F.Cu','B.Cu'],bounds_mm=[0,11,6,30])
    board=loads('''(kicad_pcb (version 20260206) (generator pcbnew) (general (thickness 1.6))
      (paper "A4") (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
      (gr_rect (start 0 0) (end 20 40) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts")))''')
    members=[];track_ids=[]
    for i,(y,x,gap,classified) in enumerate(((4,5,.2,True),(8,5,.14,True),(15,5,.14,True),(22,5.01,.14,True),(35,5,.2,False))):
        circle=str(UUID(int=100+i));track=uid(doc.uuid,'LINE',f't{i}');track_ids.append(track)
        if i==0:
            board.append(loads(f'''(footprint "source slot" (layer "F.Cu") (uuid "{UUID(int=500)}") (at 0 0)
              (attr through_hole board_only exclude_from_bom exclude_from_pos_files)
              (fp_circle (center {x} {y}) (end {x+1} {y}) (stroke (width 0.0254) (type default)) (fill none) (layer "Edge.Cuts") (uuid "{circle}")))'''))
        else:
            board.append(loads(f'(gr_circle (center {x} {y}) (end {x+1} {y}) (stroke (width 0.0254) (type default)) (fill none) (layer "Edge.Cuts") (uuid "{circle}"))'))
        t=x+1+.05+gap
        board.append(loads(f'(segment (start {t} {y-.1}) (end {t} {y+.1}) (width 0.1) (layer "F.Cu") (net "N{i}") (uuid "{track}"))'))
        doc.records.append(N(kind='LINE',identifier=f't{i}'))
        if classified:members.append(circle)
    return board,doc,model,members,[area],track_ids


class SlotTest(unittest.TestCase):
    def test_scope_keeps_drill_outline_and_unknown_graphics_separate(self):
        board,doc,model,members,areas,_=fixture();before=deepcopy(board)
        plan=PlannedRules();report=apply_slot_clearances(plan,board,doc,model,members,areas,EDITOR)
        self.assertEqual(len(report['written']),6)
        self.assertFalse(report['blocked'])
        def without_groups(tree):
            return [without_groups(n) if isinstance(n,list) else n for n in tree
                    if not(isinstance(n,list) and n and str(n[0])=='group')]
        self.assertEqual(without_groups(board),before)
        self.assertEqual({tuple(r['cell']) for r in plan.rules},{(8,0),(8,1),(8,3)})
        self.assertTrue(all(SLOT_SCOPE in r['condition'] for r in plan.rules))
        self.assertTrue(all(r['constraint']=='edge_clearance' for r in plan.rules))

    def test_unknown_duplicate_inactive_or_overlapping_data_is_not_mapped(self):
        for variant in ('editor','missing','duplicate','net','table','conflict'):
            with self.subTest(variant=variant):
                board,doc,model,members,areas,_=fixture();editor=EDITOR
                if variant=='editor':editor='unknown'
                if variant=='missing':members.append(str(UUID(int=999)))
                if variant=='duplicate':members.append(members[0])
                if variant=='net':model.selectors.append(N(target_type='NET',target='X',ruleKeyValue={'SAFE':'fine'}))
                if variant=='table':model.rules[0].context.isForAll='LAYER'
                if variant=='conflict':board.append(loads(f'(group "user" (uuid "{UUID(int=999)}") (members "{members[0]}"))'))
                before=deepcopy(board);plan=PlannedRules();report=apply_slot_clearances(plan,board,doc,model,members,areas,editor)
                self.assertTrue(report['blocked']);self.assertFalse(plan.rules);self.assertEqual(board,before)

    def test_unverified_region_keeps_native_fallback_for_both_objects(self):
        for overlap in (False,True):
            board,doc,model,members,areas,_=fixture()
            if overlap:
                areas.append({**areas[0],'source_id':'second','name':'other area'})
                doc.records.append(N(kind='REGION',identifier='second',data={'path':[['R',0,0,6,19,0,0]]}))
                model.selectors.append(N(target_type='REGION',target='second',ruleKeyValue={'SAFE':'fine'}))
            else:doc.records[0].data['path'][0][-2]=1
            plan=PlannedRules();report=apply_slot_clearances(plan,board,doc,model,members,areas,EDITOR)
            self.assertTrue(report['blocked']);self.assertEqual(len(plan.rules),3)
            self.assertTrue(all('!A.intersectsArea' in r['condition'] and '!B.intersectsArea' in r['condition'] for r in plan.rules))

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_native_default_region_cardinal_boundary_save_and_edit(self):
        with TemporaryDirectory() as temp:
            root=Path(temp);project=root/'project';project.mkdir()
            board,doc,model,members,areas,track_ids=fixture();plan=PlannedRules()
            apply_slot_clearances(plan,board,doc,model,members,areas,EDITOR)
            write(project/'project.kicad_pcb',board);(project/'project.kicad_pro').write_text('{}',encoding='utf8')
            runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/'work')
            for edited,expected in ((False,{1,3,4}),(True,{4})):
                if edited:
                    for r in plan.rules:r['bounds']['min']='0.1'
                (project/'project.kicad_dru').write_text(render_rules(plan),encoding='utf8')
                raw=runner.analyse_saved(project,str(edited),parity=False,rpt=False)
                self.assertFalse([v for v in raw['violations'] if v['type']=='invalid_outline'])
                hits={i['uuid'] for v in raw['violations'] if v['type']=='copper_edge_clearance' for i in v['items']}
                self.assertEqual({i for i,key in enumerate(track_ids) if key in hits},expected)

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_single_layer_and_circle_region_use_source_points_after_edit_and_reopen(self):
        for shape in ('rectangle','circle'):
            with self.subTest(shape=shape), TemporaryDirectory() as temp:
                board,doc,model,members,areas,track_ids=fixture()
                area=areas[0];area.update(source_layer_id=1,layers=['F.Cu'])
                if shape=='circle':
                    doc.records[0].data['path']=[['CIRCLE',5,-15,2]]
                    area.update(bounds_mm=[3,13,7,17],source_circle_mm=[5,15,2])
                    # Circle 3 is within the bounding square but its axis extrema
                    # are outside the source circle. Its nearby track is outside.
                    slot=next(n for n in nodes(board,'gr_circle') if value(n,'uuid')==str(UUID(int=103)))
                    one(slot,'center')[1:]=[6.4,16.4];one(slot,'end')[1:]=[6.8,16.4]
                    line=nodes(board,'segment')[3]
                    one(line,'start')[1:]=[6.99,16.3];one(line,'end')[1:]=[6.99,16.5]
                other=deepcopy(nodes(board,'segment')[2]);back_id=uid(doc.uuid,'LINE','back')
                one(other,'layer')[1]='B.Cu';one(other,'uuid')[1]=back_id
                one(other,'net')[1]='back';board.append(other)
                doc.records.append(N(kind='LINE',identifier='back'))
                plan=PlannedRules();result=apply_slot_clearances(plan,board,doc,model,members,areas,EDITOR)
                self.assertFalse(result['blocked'])
                root=Path(temp);project=root/'project';project.mkdir()
                write(project/'project.kicad_pcb',board);(project/'project.kicad_pro').write_text('{}',encoding='utf8')
                runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/'work')
                for edited in (False,True):
                    if edited:
                        for r in plan.rules:
                            if r['source_scope']==area['name']:r['bounds']['min']='0.2'
                    (project/'project.kicad_dru').write_text(render_rules(plan),encoding='utf8')
                    raw=runner.analyse_saved(project,str(edited),parity=False,rpt=False)
                    hits={i['uuid'] for v in raw['violations'] if v['type']=='copper_edge_clearance' for i in v['items']}
                    self.assertIn(back_id,hits)
                    self.assertEqual({i for i,key in enumerate(track_ids) if key in hits},
                                     {1,2,3,4} if edited else {1,3,4})

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_linear_fill_whole_containment_move_edit_and_unclassified_control(self):
        board,doc,model,members,areas,_=fixture()
        board.append(loads('''(zone (net "") (layers "F.Cu" "B.Cu") (uuid "00000000-0000-0000-0000-000000000700")
          (name "fine area") (hatch edge 0.5) (connect_pads (clearance 0)) (min_thickness 0.1)
          (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))
          (polygon (pts (xy 0 11) (xy 6 11) (xy 6 30) (xy 0 30))))'''))
        fills=[]
        for i,(x,y) in enumerate(((6.14,8),(3.67,22),(6.2,35))):
            key=str(UUID(int=600+i));fills.append(key)
            board.append(loads(f'''(gr_poly (pts (xy {x} {y-.08}) (xy {x+.2} {y-.08})
                (xy {x+.2} {y+.08}) (xy {x} {y+.08})) (stroke (width 0) (type default))
                (fill yes) (layer "F.Cu") (net "fill") (uuid "{key}"))'''))
        board.append(loads(f'(group "{LINEAR_FILL_SCOPE}" (uuid "{UUID(int=800)}") (members "{fills[0]}" "{fills[1]}"))'))
        plan=PlannedRules();apply_slot_clearances(plan,board,doc,model,members,areas,EDITOR)
        self.assertEqual(len([r for r in plan.rules if r['cell']==[8,6]]),2)
        with TemporaryDirectory() as temp:
            root=Path(temp)
            for mode,expected in (('original',{0,2}),('edited',{0,1,2}),('moved',{0,1,2})):
                pcb=deepcopy(board);rules=deepcopy(plan)
                if mode=='edited':
                    for r in rules.rules:
                        if r['cell']==[8,6] and r['source_scope']=='fine area':r['bounds']['min']='0.2'
                if mode=='moved':
                    fill=next(p for p in nodes(pcb,'gr_poly') if value(p,'uuid')==fills[1])
                    for xy in one(fill,'pts')[1:]:xy[2]+=9
                    slot=next(p for p in nodes(pcb,'gr_circle') if value(p,'uuid')==str(UUID(int=103)))
                    one(slot,'center')[2]+=9;one(slot,'end')[2]+=9
                folder=root/mode;folder.mkdir();write(folder/'project.kicad_pcb',pcb)
                (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                (folder/'project.kicad_dru').write_text(render_rules(rules),encoding='utf8')
                runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/(mode+'-work'))
                raw=runner.analyse_saved(folder,'check',parity=False,rpt=False)
                hits={i['uuid'] for v in raw['violations'] if v['type']=='copper_edge_clearance' for i in v['items']}
                self.assertEqual({i for i,key in enumerate(fills) if key in hits},expected,(mode,raw['violations']))

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'original KiCad is opt-in')
    def test_circle_graphics_keep_matrix_row_and_control_points(self):
        b,d,m,members,a,_=fixture();keys=[]
        for i,(x,y) in enumerate(((5,8),(5,15),(5,35))):
            key=str(UUID(int=1000+i));keys.append(key)
            b.append(loads(f'(gr_circle (center {x} {y}) (end {x+1.19} {y}) (stroke (width 0.1) (type default)) (fill none) (layer "F.Cu") (net "circle") (uuid "{key}"))'))
        b.append(loads(f'(group "{LINE_GROUP}" (uuid "{UUID(int=1010)}") (members "{keys[0]}" "{keys[1]}"))'))
        p=PlannedRules();apply_slot_clearances(p,b,d,m,members,a,EDITOR)
        rows=[r for r in p.rules if r['cell']==[9,8]]
        self.assertEqual(len(rows),2)
        self.assertTrue(all('content[9][8]' in r['field'] for r in rows))
        with TemporaryDirectory() as temp:
            root=Path(temp)
            for mode,expected in (('original',{0,2}),('edited',{0,1,2})):
                rules=deepcopy(p)
                if mode=='edited':
                    for r in rules.rules:
                        if r['cell']==[9,8] and r['source_scope']=='fine area':r['bounds']['min']='0.2'
                folder=root/mode;folder.mkdir();write(folder/'project.kicad_pcb',b)
                (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                (folder/'project.kicad_dru').write_text(render_rules(rules),encoding='utf8')
                runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),root/(mode+'-work'))
                raw=runner.analyse_saved(folder,'check',parity=False,rpt=False)
                hits={i['uuid'] for v in raw['violations'] if v['type']=='copper_edge_clearance' for i in v['items']}
                self.assertEqual({i for i,key in enumerate(keys) if key in hits},expected)
