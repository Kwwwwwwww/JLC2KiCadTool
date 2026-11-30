from copy import deepcopy
from dataclasses import dataclass,replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import os,json,unittest

from sexpdata import loads
from jlc2kicad_tool.conversion.pcb.epro2_footprint_vias import admit,prepare,materialize,EDITOR,SCOPE
from jlc2kicad_tool.kicad.kicad_document import nodes,one,value,write,read,S
from jlc2kicad_tool.source.epro2 import Record,Document,Epro2Error
from jlc2kicad_tool.source.epro2_design import Coverage,expr,uid
from jlc2kicad_tool.conversion.rules.epro2_footprint_vias import adapt_condition,apply,valid_carrier_rule,carrier
from jlc2kicad_tool.conversion.rules.epro2_emit import render_rules
from jlc2kicad_tool.conversion.rules.condition_compile import compact_rendered
from jlc2kicad_tool.verify.kicad_drc import KiCadRunner
from jlc2kicad_tool.verify.epro2_footprint_vias import verify_carriers


def fixture():
    via=Record('VIA','v',1,12,dict(centerX=5,centerY=6,viaDiameter=24,holeDiameter=12,viaType='NORMAL',
        ruleName='',groupId=0,unusedInnerLayers=[],topSolderExpansion=None,bottomSolderExpansion=None,
        locked=False,zIndex=1,netName=''))
    pad=Record('PAD','p',1,11,dict(num='7',centerX=5,centerY=6,padAngle=0,layerId=1,
        defaultPad=dict(padType='RECT',width=200,height=200,radius=0)))
    doc=Document('FOOTPRINT','fp',1,[Record('CANVAS','canvas',1,1,dict(originX=1,originY=2)),pad,via])
    bindings={k:Record('PAD_NET',('PAD_NET','instance',n,k),1,20+i,dict(padNet='TEST_NET'))
              for i,(k,n) in enumerate([('v','v'),('p','7')])}
    return via,pad,doc,bindings


def rule(kind,name,constraint,bounds,condition,**extra):
    return dict(type=kind,name=name,source_rule='source',source_line=1,field='ruleContext',source_value=None,
        status='MAPPED',constraint=constraint,bounds=bounds,condition=condition,layer=None,**extra)


class FootprintViaTest(unittest.TestCase):
    def test_explicit_net_and_unique_containment(self):
        via,pad,doc,b=fixture();r=admit(via,doc,b,[])
        self.assertEqual((r['number'],r['source_net'],r['alias_pad']),('7','TEST_NET','p'))
        b['v'].data['padNet']='';self.assertEqual(admit(via,doc,b,[])['number'],'')

    def test_unsupported_or_ambiguous_source_is_rejected(self):
        for case in ('missing','extra','unknown-type','stack','group','bool-size','nan','hole-large','zero','hidden',
                     'duplicate-layer','missing-binding','wrong-binding','different-net','outside','two-pads',
                     'unknown-pad','boundary','mask','lock','conflicting-net','sub-nanometre-hole-large','null-stack','locked-via'):
            with self.subTest(case=case):
                v,p,d,b=fixture()
                if case=='missing':v.data.pop('viaDiameter')
                if case=='extra':v.data['unknown']=0
                if case=='unknown-type':v.data['viaType']='BLIND'
                if case=='stack':v.data['ruleName']='unknown'
                if case=='null-stack':v.data['ruleName']=None
                if case=='group':v.data['groupId']=True
                if case=='bool-size':v.data['viaDiameter']=True
                if case=='nan':v.data['centerX']=float('nan')
                if case=='hole-large':v.data['holeDiameter']=30
                if case=='zero':v.data['holeDiameter']=0
                if case=='hidden':v.data['unusedInnerLayers']=[99]
                if case=='duplicate-layer':v.data['unusedInnerLayers']=[15,15]
                if case=='missing-binding':b.pop('v')
                if case=='wrong-binding':b['v']=Record('PAD_NET',('PAD_NET','i','bad','v'),1,1,dict(padNet='TEST_NET'))
                if case=='different-net':b['v'].data['padNet']='OTHER_NET'
                if case=='outside':v.data['centerX']=1000
                if case=='two-pads':d.records.append(deepcopy(p))
                if case=='unknown-pad':p.data['defaultPad']['padType']='UNKNOWN'
                if case=='boundary':v.data['centerX']=p.data['centerX']+100-12
                if case=='mask':v.data['topSolderExpansion']=1
                if case=='lock':v.data['locked']='yes'
                if case=='locked-via':v.data['locked']=True
                if case=='conflicting-net':v.data['netName']='CONFLICT'
                if case=='sub-nanometre-hole-large':v.data['holeDiameter']=24.00000001
                with self.assertRaises((ValueError,KeyError,TypeError)):admit(v,d,b,[15,16])

    def test_rule_projection_does_not_edit_source_and_moves_alias_as_one_footprint(self):
        @dataclass(frozen=True)
        class Design:
            pcb:object
            snapshot:object
        v,p,doc,b=fixture()
        pcb=Document('PCB','board',1,[Record('LAYER',('LAYER',i),1,1,dict(use=True,layerType='COPPER')) for i in (1,2)])
        snap=SimpleNamespace(project={'editorVersion':EDITOR},diagnostics=[])
        design=Design(pcb,snap);original=deepcopy(pcb.records)
        inst=SimpleNamespace(row=Record('COMPONENT','instance',1,1,dict(x=100,y=200,angle=90,layerId=1)),ref='TEST')
        model=SimpleNamespace(rules=[SimpleNamespace(kind='SOLDER',default=True,context=SimpleNamespace(viaTopExpan=-1000,viaBotExpan=-1000))],selectors=[])
        ev=Coverage(snap);view,ctx=prepare(design,{'instance':(inst,doc)},{'instance':b},model,ev)
        self.assertEqual(pcb.records,original);self.assertIsNot(view,design)
        projected=view.pcb.records[-1];self.assertEqual((projected.data['centerX'],projected.data['centerY']),(96,204))
        item,=ctx['items'];key=item['native_uuid']
        fp=expr('footprint','test',expr('property','Reference','TEST'),expr('layer','F.Cu'),expr('at',2.54,-5.08,90),expr('uuid',item['fp_uuid']))
        native=expr('via',expr('at',2.4384,-5.1816),expr('size',.6096),expr('drill',.3048),expr('net','TEST_NET'),expr('uuid',key))
        board=expr('kicad_pcb',fp,native,expr('group','source role',expr('uuid','group'),expr('members',key)))
        lib=expr('footprint','test');report=materialize(board,{'test':lib},{'fp':'test'},ctx,ev)
        self.assertFalse(nodes(board,'via'));self.assertFalse(nodes(board,'group'))
        pad,=nodes(fp,'pad');self.assertEqual(pad[1],'7');self.assertEqual(one(pad,'at')[1:],[.1016,-.1016])
        self.assertEqual(value(pad,'drill'),.3048);self.assertEqual(value(pad,'net'),'TEST_NET')
        self.assertEqual({g[1] for g in nodes(fp,'group')},{'source role',SCOPE})
        self.assertEqual({g[1] for g in nodes(lib,'group')},{'source role',SCOPE})
        self.assertEqual(report['library_objects'],1)
        self.assertIsNone(one(nodes(lib,'pad')[0],'net'))
        self.assertEqual(verify_carriers(board,report,['F.Cu','B.Cu']),1)
        self.assertEqual(verify_carriers(lib,report,['F.Cu','B.Cu'],library='test'),1)
        for case in ('missing','plating','drill','alias','network','size','mask','group','connection','inactive-layer'):
            with self.subTest(readback=case):
                altered=deepcopy(board);afp,=nodes(altered,'footprint');apad,=nodes(afp,'pad')
                if case=='missing':afp.remove(apad)
                if case=='plating':apad[2]=S('np_thru_hole')
                if case=='drill':one(apad,'drill')[1]=.1
                if case=='alias':apad[1]='bad'
                if case=='network':one(apad,'net')[1]='bad'
                if case=='size':one(apad,'size')[1]=.1
                if case=='mask':one(apad,'layers').append('*.Mask')
                if case=='group':afp.remove(next(g for g in nodes(afp,'group') if g[1]==SCOPE))
                if case=='connection':one(apad,'zone_connect')[1]=1
                if case=='inactive-layer':apad.append(expr('padstack',expr('mode',S('custom')),expr('layer','In1.Cu',expr('shape',S('circle')),expr('size',.1,.1))))
                with self.assertRaises(Epro2Error):verify_carriers(altered,report,['F.Cu','B.Cu'])
        for case in ('editor','back','solder','scoped-size','shared-alias'):
            with self.subTest(admission=case):
                ds=deepcopy(design);instance=deepcopy(inst);md=deepcopy(model);bb=deepcopy(b)
                instances={'instance':(instance,doc)};nets={'instance':bb}
                if case=='editor':ds.snapshot.project['editorVersion']='unknown'
                if case=='back':instance.row.data['layerId']=2
                if case=='solder':md.rules[0].context.viaTopExpan=0
                if case=='scoped-size':md.selectors=[SimpleNamespace(ruleKeyValue={'RADIUS':'other'})]
                if case=='shared-alias':
                    other=deepcopy(instance);other.row=replace(other.row,identifier='instance2')
                    instances['instance2']=(other,doc);otherb=deepcopy(bb)
                    otherb['v'].data['padNet']='';nets['instance2']=otherb
                ev=Coverage(ds.snapshot);unchanged,blocked=prepare(ds,instances,nets,md,ev)
                self.assertIs(unchanged,ds);self.assertFalse(blocked['items']);self.assertTrue(blocked['blocked'])
                self.assertTrue(ev.diagnostics);self.assertEqual(ds.pcb.records,original)

    def test_quoted_data_and_unverified_diameter_arithmetic(self):
        text="A.NetName == 'example A.Type == \\'Via\\'' && A.Type == 'Via'"
        changed=adapt_condition(text)
        self.assertTrue(changed.startswith("A.NetName == 'example A.Type == \\'Via\\''"))
        self.assertIn(SCOPE,changed)
        with self.assertRaises(Epro2Error):adapt_condition("A.Diameter / 2 > 0.1mm")
        with self.assertRaises(Epro2Error):adapt_condition("A.Hole / 2 > 0.1mm")
        self.assertIn('Hole_Size_X',adapt_condition('A.Hole == 0.3mm'))

    @unittest.skipUnless(os.environ.get('JLC_TEST_ORIGINAL_KICAD'),'requires original KiCad')
    def test_native_source_role_size_hole_and_true_violations(self):
        with TemporaryDirectory() as name:
            folder=Path(name);cli=Path(os.environ['JLC_TEST_ORIGINAL_KICAD'])
            board=loads('''(kicad_pcb (version 20260206) (generator pcbnew) (general (thickness 1.6))
              (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
              (gr_rect (start 0 0) (end 40 40) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts")))''')
            ids={}
            for tag,x in [('carrier',10),('ordinary',20)]:
                key=uid('native-role',tag);ids[tag]=key
                fp=expr('footprint',tag,expr('layer','F.Cu'),expr('at',x,10),expr('uuid',uid(tag,'fp')),
                    expr('pad','1',S('thru_hole'),S('circle'),expr('at',0,0),expr('size',.6,.6),expr('drill',.3),
                         expr('layers','*.Cu'),expr('uuid',key)))
                if tag=='carrier':
                    inner=uid(tag,'inner')
                    fp.append(expr('group','original layer role',expr('uuid',inner),expr('members',key)))
                    fp.append(expr('group',SCOPE,expr('uuid',uid(tag,'g')),expr('members',inner)))
                board.append(fp)
            plan=SimpleNamespace(rules=[
                rule('SAFE','ordinary pad hole','hole_size',{'min':'0.4'},"A.Type == 'Pad'"),
                rule('RADIUS','via outer','via_diameter',{'min':'0.35','max':'0.65'},"A.Type == 'Via' && A.Via_Type == 'Through'",through_via_comparison={'verified':True}),
                rule('RADIUS','via drill','hole_size',{'min':'0.2','max':'0.5'},"A.Type == 'Via' && A.Via_Type == 'Through'",through_via_comparison={'verified':True}),
                rule('SAFE','diameter guard','assertion',{'expression':'1'},"A.Type == 'Via' && A.Diameter == 0.6mm && A.Hole == 0.3mm")],coverage=[])
            apply(plan,board,{'items':[True]})
            self.assertTrue(all(valid_carrier_rule(r) for r in plan.rules if r.get('footprint_via_carrier')))
            (folder/'project.kicad_dru').write_text(compact_rendered(render_rules(plan),plan.rules,board=board)[0],encoding='utf8')
            (folder/'project.kicad_pro').write_text(json.dumps({'board':{'design_settings':{'rules':{'min_through_hole_diameter':.1,'min_via_annular_width':0}}}}))
            write(folder/'project.kicad_pcb',board)
            runner=KiCadRunner(cli,folder/'checks')
            for scenario,diameter in [('valid',.6),('invalid',.7)]:
                fp=nodes(board,'footprint')[0];one(nodes(fp,'pad')[0],'size')[1:]=[diameter,diameter]
                write(folder/'project.kicad_pcb',board)
                runner.analyse_saved(folder,scenario,parity=False,rpt=False)
                for stage in ('refill-save','reopened'):
                    raw=json.loads((runner.reports/f'{scenario}-{stage}.json').read_bytes())
                    errors=[v for v in raw['violations'] if v['severity']=='error']
                    holes=[v for v in errors if v['type']=='drill_out_of_range']
                    self.assertEqual(len(holes),1,(raw['violations'],(runner.commands/f'{scenario}-{stage}.json').read_text(encoding='utf8')))
                    self.assertEqual(holes[0]['items'][0]['uuid'],ids['ordinary'])
                    assertions=[v for v in errors if v['type']=='assertion_failure']
                    self.assertEqual(len(assertions),int(scenario=='invalid'),errors)
                    if assertions:self.assertEqual(assertions[0]['items'][0]['uuid'],ids['carrier'])

    @unittest.skipUnless(os.environ.get('JLC_TEST_ORIGINAL_KICAD'),'requires original KiCad')
    def test_native_safe_region_and_keepout_roles(self):
        with TemporaryDirectory() as name:
            root=Path(name);cli=Path(os.environ['JLC_TEST_ORIGINAL_KICAD'])
            for case,where,minimum,keepout in [('outside',13,'0.2',False),('region',10,'0.2',False),
                                             ('edited',13,'0.5',False),('keepout',10,'0.2',True)]:
                folder=root/case;folder.mkdir()
                board=loads('''(kicad_pcb (version 20260206) (generator pcbnew) (general (thickness 1.6))
                  (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
                  (gr_rect (start 0 0) (end 40 40) (stroke (width 0.05) (type default)) (fill none) (layer "Edge.Cuts")))''')
                key=uid('scope-test','carrier')
                board.append(expr('footprint','carrier',expr('layer','F.Cu'),expr('at',where,10),expr('uuid',uid('scope-owner')),
                    expr('pad','1',S('thru_hole'),S('circle'),expr('at',0,0),expr('size',.6,.6),expr('drill',.3),
                         expr('layers','*.Cu'),expr('net','A'),expr('uuid',key)),
                    expr('group',SCOPE,expr('uuid',uid('scope-group')),expr('members',key))))
                board.append(expr('segment',expr('start',where+.8,9),expr('end',where+.8,11),expr('width',.2),
                                  expr('layer','F.Cu'),expr('net','B'),expr('uuid',uid('scope-track'))))
                def pair(kind):return f"(A.Type == '{kind}' && B.Type == 'Track') || (B.Type == '{kind}' && A.Type == 'Track')"
                regional="(A.Type == 'Via' && A.Position_X >= 9mm && A.Position_X <= 11mm && A.Diameter == 0.6mm && A.Hole == 0.3mm && B.Type == 'Track') || (B.Type == 'Via' && B.Position_X >= 9mm && B.Position_X <= 11mm && B.Diameter == 0.6mm && B.Hole == 0.3mm && A.Type == 'Track')"
                plan=SimpleNamespace(rules=[rule('SAFE','pad track','clearance',{'min':'1'},pair('Pad')),
                    rule('SAFE','via track','clearance',{'min':minimum},pair('Via')),
                    rule('SAFE','regional via','clearance',{'min':'0.5'},regional,source_scope='test-region'),
                    rule('RADIUS','outer','via_diameter',{'min':'0.2','max':'2'},"A.Type == 'Via' && A.Via_Type == 'Through'",through_via_comparison={'verified':True}),
                    rule('RADIUS','hole','hole_size',{'min':'0.1','max':'1'},"A.Type == 'Via' && A.Via_Type == 'Through'",through_via_comparison={'verified':True})],coverage=[])
                if keepout:
                    board.append(loads('''(zone (net "") (layer "F.Cu") (name "via-prohibited")
                      (uuid "4c72d5be-a7e1-4a4b-8208-8c77cb1759cc") (hatch edge 0.5)
                      (connect_pads (clearance 0)) (min_thickness 0.25)
                      (keepout (tracks allowed) (vias not_allowed) (pads allowed) (copperpour allowed) (footprints allowed))
                      (polygon (pts (xy 9 9) (xy 11 9) (xy 11 11) (xy 9 11))))'''))
                apply(plan,board,{'items':[True]})
                write(folder/'project.kicad_pcb',board);(folder/'project.kicad_pro').write_text('{}')
                (folder/'project.kicad_dru').write_text(compact_rendered(render_rules(plan),plan.rules,board=board)[0],encoding='utf8')
                runner=KiCadRunner(cli,folder/'verification');runner.analyse_saved(folder,'scope',parity=False,rpt=False)
                for stage in ('refill-save','reopened'):
                    raw=json.loads((runner.reports/f'scope-{stage}.json').read_bytes())
                    clearance=[v for v in raw['violations'] if v['type']=='clearance']
                    self.assertEqual(len(clearance),int(case!='outside'),(case,raw['violations']))
                    if clearance:self.assertNotIn("'pad track'",clearance[0]['description'])
                    prohibited=[v for v in raw['violations'] if v['type']=='items_not_allowed']
                    self.assertEqual(len(prohibited),int(keepout),(case,raw['violations']))
                    if prohibited:self.assertEqual(prohibited[0]['items'][0]['uuid'],key)


if __name__=='__main__':unittest.main()
