from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import os
import unittest

from sexpdata import loads
from shapely import Point, Polygon
from shapely.ops import unary_union

from jlc2kicad_tool.kicad.kicad_document import S, nodes, one, value, read, write
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.native.backend import run_kicad
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.conversion.rules.epro2_gui import render_graphical_rules
from jlc2kicad_tool.conversion.rules.epro2_map import FILL_GROUP, PlannedRules
from jlc2kicad_tool.conversion.rules.epro2_footprint_regions import (
    EDITOR, POUR_OFFSET_MM, prepare_regions, render_region, apply_region_rules, valid_region_rule)
from jlc2kicad_tool.source.epro2 import Document, Record, Epro2Error
from jlc2kicad_tool.source.epro2_design import Coverage, expr, uid
from jlc2kicad_tool.verify.epro2_readback import _board_inventory, _roundtrip_geometry


def fixture():
    row=Record('REGION','circle',1,10,dict(regionType='PROHIBIT',layerId=12,groupId=0,
               prohibitType=['TRACK','COMPONENT','COPPER','FILL','PLANE'],path=[['CIRCLE',0,0,50]],width=.2,locked=False))
    doc=Document('FOOTPRINT','synthetic-region',1,[row])
    pcb=Document('PCB','synthetic-board',1,[Record('LAYER',('LAYER',k),1,i,dict(use=True,layerType='SIGNAL'))
                   for i,k in enumerate((1,15,16,2))])
    snapshot=SimpleNamespace(project={'editorVersion':EDITOR},diagnostics=[])
    design=SimpleNamespace(pcb=pcb,snapshot=snapshot)
    context=prepare_regions(design,{'instance':(None,doc)},['F.Cu','In1.Cu','In2.Cu','B.Cu'])
    evidence=Coverage(snapshot)
    fp=expr('footprint','synthetic-region',expr('layer','F.Cu'),expr('at',20,20),expr('uuid',uid('region-test','owner')))
    return row,doc,design,context,evidence,fp


class FootprintRegionTest(unittest.TestCase):
    def test_separates_original_domain_from_pour_and_preserves_other_nodes(self):
        row,doc,_,ctx,evidence,fp=fixture();before=deepcopy(fp)
        render_region(doc,row,fp,(0,0),False,0,ctx,evidence)
        self.assertEqual(fp[:len(before)],before)
        domain,pour=nodes(fp,'zone')
        self.assertEqual(set(one(domain,'layers')[1:]),set(ctx['copper_layers']))
        self.assertEqual(str(value(one(domain,'keepout'),'tracks')),'not_allowed')
        self.assertEqual(str(value(one(domain,'keepout'),'footprints')),'not_allowed')
        for item in ('vias','pads','copperpour'):
            self.assertEqual(str(value(one(domain,'keepout'),item)),'allowed')
        self.assertEqual(str(value(one(pour,'keepout'),'copperpour')),'not_allowed')
        for item in ('tracks','vias','pads','footprints'):
            self.assertEqual(str(value(one(pour,'keepout'),item)),'allowed')
        proof=ctx['written'][0]
        self.assertEqual(proof['target_center_mm'],[20,20])
        self.assertEqual(proof['target_original_radius_mm'],1.27)
        self.assertEqual(proof['source_pour_extra_clearance_mm'],POUR_OFFSET_MM)
        self.assertGreaterEqual(proof['circle_envelope']['minimum_radius_mm'],1.27+POUR_OFFSET_MM)
        self.assertLess(proof['circle_envelope']['maximum_radius_mm']-(1.27+POUR_OFFSET_MM),.000004)

    def test_invalid_or_unverified_source_is_atomic(self):
        variants=('version','type','layer','group','group-bool','flags-empty','flags-string','flags-unknown',
                  'flags-duplicate','path','multi-path','zero-radius','nan-radius','too-large','missing-width','lock',
                  'fill-identity','planes','unknown-field')
        for variant in variants:
            row,doc,_,ctx,evidence,fp=fixture();d=row.data
            if variant=='version':ctx['editor_version']='unknown'
            if variant=='type':d['regionType']='UNKNOWN'
            if variant=='layer':d['layerId']=1
            if variant=='group':d['groupId']=1
            if variant=='group-bool':d['groupId']=False
            if variant=='flags-empty':d['prohibitType']=[]
            if variant=='flags-string':d['prohibitType']='TRACK'
            if variant=='flags-unknown':d['prohibitType'].append('VIA')
            if variant=='flags-duplicate':d['prohibitType'].append('TRACK')
            if variant=='path':d['path']=[[0,0,'L',1,1]]
            if variant=='multi-path':d['path']*=2
            if variant=='zero-radius':d['path'][0][3]=0
            if variant=='nan-radius':d['path'][0][3]=float('nan')
            if variant=='too-large':d['path'][0][3]=100000
            if variant=='missing-width':del d['width']
            if variant=='lock':d['locked']='false'
            if variant=='fill-identity':ctx['fill_blockers']=['unverified source identity']
            if variant=='planes':ctx['plane_present']=True
            if variant=='unknown-field':d['future_geometry_transform']=[1,2,3]
            original=deepcopy(fp)
            with self.subTest(variant=variant),self.assertRaises((Epro2Error,KeyError)):
                render_region(doc,row,fp,(0,0),False,0,ctx,evidence)
            self.assertEqual(fp,original);self.assertFalse(ctx['written']);self.assertFalse(ctx['rules'])

    def test_context_does_not_guess_fill_or_plane_identity(self):
        for variant in ('teardrop','unnetted','footprint-fill','plane'):
            row,doc,design,_,_,_=fixture()
            if variant in ('teardrop','unnetted'):
                design.pcb.records.append(Record('TEARDROP' if variant=='teardrop' else 'FILL','extra',1,22,dict(layerId=1,netName='')))
            if variant=='footprint-fill':doc.records.append(Record('FILL','extra',1,22,dict(layerId=1,netName='N')))
            if variant=='plane':design.pcb.records.append(Record('LAYER_FILL',('LAYER_FILL',15),1,22,dict(fill=[])))
            ctx=prepare_regions(design,{'instance':(None,doc)},['F.Cu','In1.Cu','In2.Cu','B.Cu'])
            with self.subTest(variant=variant):
                self.assertTrue(ctx['plane_present'] if variant=='plane' else ctx['fill_blockers'])

    def test_rule_identity_inventory_and_gui_provenance(self):
        row,doc,_,ctx,evidence,fp=fixture()
        render_region(doc,row,fp,(0,0),False,0,ctx,evidence)
        board=expr('kicad_pcb',fp)
        plan=PlannedRules(rules=[],coverage=[])
        report=apply_region_rules(plan,board,ctx)
        self.assertFalse(report['blocked']);self.assertEqual(len(plan.rules),1)
        self.assertTrue(valid_region_rule(plan.rules[0]))
        self.assertIn('(constraint disallow graphic)',render_rules(plan))
        gui_report=dict(rules=[],selectors=[],pours=[],board_constraints=[],row_types=[])
        text,_=render_graphical_rules(plan.rules,gui_report)
        self.assertIn('(constraint disallow graphic)',text)
        bad=deepcopy(plan.rules[0]);bad['condition']='A.Type == \'Graphic\''
        with self.assertRaises(Epro2Error):render_graphical_rules([bad],gui_report)
        ctx['expected_fill_members']=['missing'];blocked=PlannedRules(rules=[],coverage=[])
        result=apply_region_rules(blocked,board,ctx)
        self.assertTrue(result['blocked']);self.assertFalse(blocked.rules)

    def test_original_and_pour_flags_are_independent(self):
        for flags,want_domain,want_pour in ((['FILL'],set(),False),(['COPPER'],set(),True),
                (['TRACK'],{'tracks'},False),(['COMPONENT'],{'footprints'},False),(['PLANE'],set(),False)):
            row,doc,_,ctx,evidence,fp=fixture();row.data['prohibitType']=flags
            render_region(doc,row,fp,(0,0),False,0,ctx,evidence)
            zones=nodes(fp,'zone');self.assertEqual(len(zones),2 if want_pour else 1)
            actual={str(n[0]) for n in one(zones[0],'keepout')[1:] if str(n[1])=='not_allowed'}
            self.assertEqual(actual,want_domain)

    def test_nested_fixed_fill_membership_and_invalid_graphs(self):
        for variant in ('valid','missing','cycle','duplicate-members','multiple-parents','duplicate-id','non-copper','non-graphic'):
            row,doc,_,ctx,evidence,fp=fixture()
            render_region(doc,row,fp,(0,0),False,0,ctx,evidence)
            leaf=expr('gr_circle',expr('uuid','leaf'),expr('layer','F.Cu'))
            parent=expr('group',FILL_GROUP,expr('uuid','root'),expr('members','child'))
            child=expr('group','nested fixed copper',expr('uuid','child'),expr('members','leaf'))
            board=expr('kicad_pcb',fp,leaf,parent,child)
            ctx['expected_fill_members']=['leaf']
            if variant=='missing':one(child,'members')[1]='absent'
            if variant=='cycle':one(child,'members')[1]='root'
            if variant=='duplicate-members':one(child,'members').append('leaf')
            if variant=='multiple-parents':one(parent,'members').append('leaf')
            if variant=='duplicate-id':board.append(deepcopy(leaf))
            if variant=='non-copper':one(leaf,'layer')[1]='F.Mask'
            if variant=='non-graphic':leaf[0]=S('segment')
            plan=PlannedRules(rules=[],coverage=[])
            report=apply_region_rules(plan,board,ctx)
            with self.subTest(variant=variant):
                self.assertEqual(bool(plan.rules),variant=='valid')
                self.assertEqual(bool(report['blocked']),variant!='valid')

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'stock KiCad is opt-in')
    def test_native_pour_offset_requires_copper_flag(self):
        with TemporaryDirectory() as temp:
            for prohibit in (True,False):
                row,doc,_,ctx,evidence,fp=fixture()
                if not prohibit:row.data['prohibitType'].remove('COPPER')
                render_region(doc,row,fp,(0,0),False,0,ctx,evidence)
                board=loads('''(kicad_pcb (version 20260206) (generator pcbnew) (general (thickness 1.6))
                  (layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
                  (gr_rect (start 0 0) (end 50 50) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts"))
                  (footprint "anchor" (layer "F.Cu") (at 28 28)
                    (pad "1" smd circle (at 0 0) (size 1 1) (layers "F.Cu") (net "GND") (zone_connect 2)))
                  (zone (uuid "8db7b5c6-9cae-4526-9ca3-631e7a50a300") (net "GND") (layer "F.Cu")
                    (hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.1016)
                    (fill (thermal_gap 0.3) (thermal_bridge_width 0.3) (island_removal_mode 0))
                    (polygon (pts (xy 10 10) (xy 30 10) (xy 30 30) (xy 10 30)))))''')
                board.append(fp);folder=Path(temp)/str(prohibit);folder.mkdir()
                write(folder/'project.kicad_pcb',board)
                (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
                (folder/'project.kicad_dru').write_text('(version 1)\n',encoding='utf8')
                runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),folder/'verification')
                runner.analyse_saved(folder,'pour',parity=False,rpt=False)
                saved=read(folder/'project.kicad_pcb');zone=next(z for z in nodes(saved,'zone') if value(z,'net')=='GND')
                copper=unary_union([Polygon([p[1:3] for p in nodes(one(f,'pts'),'xy')]).buffer(0)
                                   for f in nodes(zone,'filled_polygon')])
                distance=copper.distance(Point(20,20))
                if prohibit:
                    self.assertGreaterEqual(distance,1.27+POUR_OFFSET_MM-.000001)
                    self.assertLessEqual(distance,1.27+POUR_OFFSET_MM+.000004)
                else:self.assertEqual(distance,0)

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'stock KiCad is opt-in')
    def test_native_library_rotation_flip_translation_and_reload(self):
        row,doc,_,ctx,evidence,_=fixture();row.data['path']=[['CIRCLE',30,-40,50]]
        anchor=(10,20)
        template=expr('footprint','region-fixture',expr('version',20260206),expr('generator',S('pcbnew')),
                      expr('layer','F.Cu'),expr('uuid',uid('library-region')))
        render_region(doc,row,template,anchor,False,0,ctx,evidence)
        with TemporaryDirectory() as temp:
            folder=Path(temp);library=folder/'region.pretty';library.mkdir()
            write(library/'region-fixture.kicad_mod',template)
            cases=[]
            for back in (False,True):
                for angle in (0,37,90,180,270):
                    label=f'{angle}-{back}'
                    fp=expr('footprint','region-fixture',expr('layer','B.Cu' if back else 'F.Cu'),
                            expr('at',40,30,angle),expr('uuid',uid('posed-region',label)))
                    render_region(doc,row,fp,anchor,back,angle,ctx,evidence)
                    board=loads('''(kicad_pcb (version 20260206) (generator pcbnew) (general (thickness 1.6))
                      (layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal)))''')
                    board.append(fp);write(folder/(label+'.kicad_pcb'),board)
                    cases.append(dict(label=label,angle=angle,back=back))
            (folder/'cases.json').write_text(json.dumps(cases),encoding='utf8')
            helper=folder/'native_motion.py'
            helper.write_text('''from pathlib import Path
import json,math
import pcbnew,wx
wx.Log.SetActiveTarget(wx.LogStderr())
assert pcbnew.GetBuildVersion()=='10.0.6'
root=Path(__file__).resolve().parent
cases=json.loads((root/'cases.json').read_bytes())
results=[]
for case in cases:
    angle=case['angle'];back=case['back'];label=case['label']
    native=pcbnew.BOARD();native.SetCopperLayerCount(4)
    fp=pcbnew.FootprintLoad(str(root/'region.pretty'),'region-fixture',True);assert fp is not None
    native.Add(fp);origin=pcbnew.VECTOR2I(40000000,30000000);fp.SetPosition(origin)
    if back:fp.Flip(origin,pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
    fp.SetOrientationDegrees(angle)
    direct=pcbnew.LoadBoard(str(root/(label+'.kicad_pcb')))
    theta=math.radians(angle);x,y=508000,(-1524000 if back else 1524000)
    expected=(40000000+round(x*math.cos(theta)+y*math.sin(theta)),30000000+round(-x*math.sin(theta)+y*math.cos(theta)))
    move=pcbnew.VECTOR2I(1234567,-2345678)
    for kind,board in [('library',native),('direct',direct)]:
        owner,=list(board.GetFootprints());owner.Move(move)
        path=root/(label+'-'+kind+'-saved.kicad_pcb');assert pcbnew.SaveBoard(str(path),board)
        loaded=pcbnew.LoadBoard(str(path));owner,=list(loaded.GetFootprints());zones=list(owner.Zones());assert len(zones)==2
        for zone in zones:
            assert zone.GetIsRuleArea()
            assert set(zone.GetLayerSet().Seq())=={pcbnew.F_Cu,pcbnew.B_Cu,pcbnew.In1_Cu,pcbnew.In2_Cu},list(zone.GetLayerSet().Seq())
            assert not zone.GetDoNotAllowVias() and not zone.GetDoNotAllowPads()
            box=zone.GetBoundingBox();center=box.Centre();want=(expected[0]+move.x,expected[1]+move.y)
            assert max(abs(center.x-want[0]),abs(center.y-want[1]))<=2,(label,kind,zone.GetZoneName(),center,want)
            pour=zone.GetZoneName().endswith(' pour')
            assert zone.GetDoNotAllowZoneFills()==pour
            assert zone.GetDoNotAllowTracks()==(not pour) and zone.GetDoNotAllowFootprints()==(not pour)
            expected_diameter=2545080 if pour else 2540000
            assert abs(box.GetWidth()-expected_diameter)<=12 and abs(box.GetHeight()-expected_diameter)<=12,(label,kind,box.GetWidth(),box.GetHeight(),expected_diameter)
        results.append(dict(label=label,kind=kind,zones=len(zones),back=owner.GetLayer()==pcbnew.B_Cu))
        assert (owner.GetLayer()==pcbnew.B_Cu)==back
(root/'motion-proof.json').write_text(json.dumps(results),encoding='utf8')
print('native library/direct region motion controls',len(results))
''',encoding='utf8')
            stock=Path(os.environ['JLC_TEST_ORIGINAL_KICAD']).with_name('python.exe')
            result=run_kicad(stock,['-B','-X','utf8',str(helper)],folder,folder/'runtime',timeout=180)
            self.assertEqual(result.exit_code,0,(result.stdout,result.stderr))
            proof=json.loads((folder/'motion-proof.json').read_bytes())
            self.assertEqual(len(proof),20)

    @unittest.skipUnless(os.getenv('JLC_TEST_ORIGINAL_KICAD'),'stock KiCad is opt-in')
    def test_native_scope_refill_and_nested_zone_readback(self):
        row,doc,_,ctx,evidence,fp=fixture()
        render_region(doc,row,fp,(0,0),False,0,ctx,evidence)
        board=loads('''(kicad_pcb (version 20260206) (generator pcbnew) (general (thickness 1.6))
          (layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal)
          (25 "Edge.Cuts" user) (31 "F.CrtYd" user))
          (gr_rect (start 0 0) (end 80 60) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts")))''')
        board.append(fp)
        fp_second=expr('footprint','synthetic-region',expr('layer','F.Cu'),expr('at',60,20),expr('uuid',uid('region-test','owner-second')))
        render_region(doc,row,fp_second,(0,0),False,0,ctx,evidence);board.append(fp_second)
        control_ids={name:uid('region-native',name) for name in ('inside','inside-second','inner','outside','via','fill','fill-second','plain','alien')}
        for label,a,b,layer in (('inside',(20,20),(20.2,20),'F.Cu'),('inside-second',(60,20),(60.2,20),'F.Cu'),('inner',(20,20.5),(20.2,20.5),'In1.Cu'),
                    ('outside',(21.27127,19.99),(21.27127,20.01),'F.Cu')):
            board.append(expr('segment',expr('start',*a),expr('end',*b),expr('width',.000002),
                              expr('layer',layer),expr('net','N'),expr('uuid',control_ids[label])))
        board.append(expr('via',expr('at',19.5,20),expr('size',.4),expr('drill',.2),
                          expr('layers','F.Cu','B.Cu'),expr('net','N'),expr('uuid',control_ids['via'])))
        for label,x in (('fill',20.5),('fill-second',60.5),('plain',19.5)):
            board.append(expr('gr_circle',expr('center',x,20.5),expr('end',x+.1,20.5),
                expr('stroke',expr('width',0),expr('type',S('default'))),expr('fill',S('yes')),expr('layer','F.Cu'),
                expr('net','N'),expr('uuid',control_ids[label])))
        subgroup=uid('native-region','fill-subgroup')
        board.append(expr('group',FILL_GROUP,expr('uuid',uid('native-region','fill-group')),expr('members',control_ids['fill'],subgroup)))
        board.append(expr('group','nested fixed copper',expr('uuid',subgroup),expr('members',control_ids['fill-second'])))
        ctx['expected_fill_members']=sorted([control_ids['fill'],control_ids['fill-second']])
        board.append(loads(f'''(footprint "alien" (layer "F.Cu") (at 20 20) (uuid "{control_ids['alien']}")
            (fp_rect (start -0.2 -0.2) (end 0.2 0.2) (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd")))'''))
        plan=PlannedRules(rules=[],coverage=[]);apply_region_rules(plan,board,ctx)
        text,_=render_graphical_rules(plan.rules,dict(rules=[],selectors=[],pours=[],board_constraints=[],row_types=[]))
        with TemporaryDirectory() as temp:
            folder=Path(temp);write(folder/'project.kicad_pcb',board)
            (folder/'project.kicad_pro').write_text('{}',encoding='utf8')
            (folder/'project.kicad_dru').write_text(text,encoding='utf8')
            runner=KiCadRunner(Path(os.environ['JLC_TEST_ORIGINAL_KICAD']),folder/'verification')
            runner.analyse_saved(folder,'scope',parity=False,rpt=False)
            for stage in ('refill-save','reopened'):
                raw=json.loads((runner.reports/f'scope-{stage}.json').read_bytes())
                actual={i['uuid'] for v in raw['violations'] if v['type']=='items_not_allowed' for i in v['items']}
                relevant=actual & set(control_ids.values())
                self.assertEqual(relevant,{control_ids[k] for k in ('inside','inside-second','inner','fill','fill-second','alien')},(stage,raw))
                self.assertNotIn(value(fp,'uuid'),actual)
                self.assertNotIn(value(fp_second,'uuid'),actual)
            before={k:v for k,v in _board_inventory(board).items() if v['kind']=='zone'}
            after={k:v for k,v in _board_inventory(read(folder/'project.kicad_pcb')).items() if v['kind']=='zone'}
            self.assertEqual(len(before),4)
            self.assertFalse(_roundtrip_geometry(before,after)['differences'])
            corrupted=deepcopy(after);next(iter(corrupted.values()))['attributes']['keepout']=[]
            self.assertTrue(_roundtrip_geometry(before,corrupted)['differences'])
